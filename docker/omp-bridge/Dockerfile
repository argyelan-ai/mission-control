# docker/omp-bridge/Dockerfile — third harness image (ADR-045).
#
# Parallel to mc-agent-base (openclaude) and mc-claude-agent (native claude).
# Window 0 runs `bridge.py --serve` (the persistent poll -> omp -> lifecycle
# driver) instead of an interactive openclaude pane scraped by poll.sh.
#
# Build via:  scripts/build-agent-images.sh mc-omp-agent
# which materialises the mc CLI (scripts/mc-cli/) into ./mc-cli in this context.
#
# omp is NOT an npm package — the npm name "omp" is an unrelated squat. omp is a
# standalone Bun-compiled binary distributed as a GitHub release asset. We fetch
# omp-linux-arm64 (the Mac-Mini-M4 / DGX-Spark target is arm64) and verify its
# sha256 against the pin. glibc-linked -> a glibc base (debian-slim), NOT Alpine
# (musl), or the binary's loader is missing at runtime.

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

# ca-certificates floor = the eMudhra fix (Oct 2026: the intermediates' keys
# leaked). The apt line below upgrades the package and the build FAILS below
# this version — a stale base image can no longer ship the old bundle, and a
# cached layer only exists if it passed. backend/tests/test_image_security_floor.py
# guards the value per distro.
ARG CA_CERTIFICATES_MIN=20250419~deb12u2
# Base tools — same surface as mc-agent-base so the container lifecycle
# (health-check tmux pane, recycler, git workflow) behaves identically. omp
# bundles its own runtime and the mc CLI is Python; Node.js is installed right
# below for the AGENT's own work (checking the JS it writes), not for the harness.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        curl \
        ca-certificates \
        python3 \
        python3-pip \
        python3-venv \
        # procps: pgrep/ps for omp-recycler.sh proc_alive/bridge_rss_mb —
        # without it the recycler kills the healthy bridge every 30s (crash loop)
        procps \
        bash \
        openssh-client \
        tmux \
        pandoc \
        # ffmpeg + imagemagick: edit video/audio and images (thumbnails,
        # format conversion, cropping screenshots). The omp agent lacked them on 2026-10-04
        # ("No ffmpeg, no imagemagick") on media tasks.
        ffmpeg \
        imagemagick \
        # poppler-utils: the CLIs' `Read` tool renders PDF pages with
        # `pdftoppm`. Without the package every multi-page PDF fails with
        # "pdftoppm is not installed" — and the obvious workaround (macOS
        # `sips`) only renders page 1, so a multi-page document stays
        # unreadable. Noticed 2026-08-19, when the first file attachment in the
        # sessions chat was a PDF: the agent read images at once, PDFs not at all.
        poppler-utils \
        # socat: local CDP relay (cdp-relay.sh) — omp's browser tool attaches
        # through it to the shared agent browser (cdp-browser), because
        # Chromium rejects service names in the Host header and omp's own Chrome
        # does not exist on arm64.
        socat \
    # github CLI (not in default Debian repos) via the official apt source
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/* \
    && v="$(dpkg-query -W -f='${Version}' ca-certificates)" \
    && echo "ca-certificates $v (floor ${CA_CERTIFICATES_MIN})" \
    && dpkg --compare-versions "$v" ge "${CA_CERTIFICATES_MIN}"

# --- Node.js for the agent's own checks (pinned LTS, verified tarball) ---
# An omp agent that writes a web page must be able to check its JS itself:
# `node --check app.js`, `node -e …`, `npx <tool>`. Without node (live
# 21.10.2026) an agent searched for node/npx/chromium, found nothing, failed to
# pip-build a JS parser (no compiler here) and fell back to a Python parser.
# `node --check` reads .js/.mjs/.cjs, not .html: an inline <script> is checked
# in the browser (omp's browser tool, see the omp card) or extracted first.
# Not omp's own runtime: `BUN_BE_BUN=1 omp` is Bun, but its `--check` RUNS the
# file instead of parsing it, and the variable leaks into child processes (an
# `omp` started from such a script answers as Bun). So: real Node.
# Official nodejs.org release tarball, linux-arm64 like omp below (the image is
# arm64-only). NODE_SHA256 = the tarball's line in the release's signed
# SHASUMS256.txt. Only bin/ and lib/ are unpacked (node, npm, npx, corepack),
# plus the LICENSE; headers and docs are left out — nothing here compiles
# native addons.
# This layer sits BEFORE omp on purpose: a changed layer rebuilds every layer
# after it, and the in-app CLI update (ADR-058) bumps omp — with Node after
# omp, every omp bump downloaded Node again and failed when nodejs.org was down.
# Override at build: --build-arg NODE_VERSION=<ver> --build-arg NODE_SHA256=<sha>
# tests/test_image_has_node.py guards the pin and, with MC_OMP_IMAGE set, the
# built image.
ARG NODE_VERSION=24.22.1
ARG NODE_SHA256=33c37be234ba8bee041961047b19160f4d7d0f164e8e246f78bdd10feff148b3
RUN curl -fsSL \
        "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-arm64.tar.gz" \
        -o /tmp/node.tar.gz \
    && echo "${NODE_SHA256}  /tmp/node.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/node.tar.gz -C /usr/local --strip-components=1 --no-same-owner \
        "node-v${NODE_VERSION}-linux-arm64/bin" "node-v${NODE_VERSION}-linux-arm64/lib" \
    && mkdir -p /usr/local/share/doc/nodejs \
    && tar -xzf /tmp/node.tar.gz -C /usr/local/share/doc/nodejs --strip-components=1 --no-same-owner \
        "node-v${NODE_VERSION}-linux-arm64/LICENSE" \
    && rm /tmp/node.tar.gz \
    && node --version \
    && npm --version \
    && npx --version
# NPM_CONFIG_UPDATE_NOTIFIER=false: no "new npm version, run npm install -g
# npm@…" notice after every npx — the agent would read it as a task, and as the
# agent user a global install into /usr/local fails anyway. The pin above is
# the update path.
# NPM_CONFIG_YES=true: omp's bash tool runs a command under a PTY when the model
# asks for one in the native TUI; there `npx <tool>` stops at "Ok to proceed?
# (y)" and nobody answers, so the call hangs until its timeout. Without a PTY
# npm already says yes on its own — this only removes the hang.
ENV NPM_CONFIG_UPDATE_NOTIFIER=false \
    NPM_CONFIG_YES=true

# --- omp install (verified GitHub release binary; pin + sha256 overridable) ---
# The canonical pin lives in docker/cli-versions.json; scripts/build-agent-images.sh
# passes it as build args. These defaults mirror that pin so a bare `docker build`
# installs the same binary. sha256 = the GitHub release asset digest of
# omp-linux-arm64. Override at build:
#   --build-arg OMP_VERSION=<ver> --build-arg OMP_SHA256=<sha>
# A new version can put its question about a plan differently, and an approval
# must never pass for an ordinary question. Before the pin is raised: do what
# test_these_are_the_words_of_the_omp_that_is_pinned says
# (tests/test_acp_chat_plan_approval.py), it is red until then.
ARG OMP_VERSION=18.14.2
ARG OMP_SHA256=afbdf04be3ddbe34a07e91c913ddb6d335a3a0210f520ac5a197a245888ad63e
RUN curl -fsSL \
        "https://github.com/can1357/oh-my-pi/releases/download/v${OMP_VERSION}/omp-linux-arm64" \
        -o /usr/local/bin/omp \
    && echo "${OMP_SHA256}  /usr/local/bin/omp" | sha256sum -c - \
    && chmod +x /usr/local/bin/omp \
    && /usr/local/bin/omp --version
LABEL mc.cli.name="omp" mc.cli.version="${OMP_VERSION}"

# Non-root user (mirrors mc-agent-base).
RUN groupadd -r agent && useradd -r -g agent -s /bin/bash -m agent

# Office-format libs for document skills (pure-Python, ARM-neutral) — parity
# with mc-agent-base so an omp agent can produce Word/Excel/PowerPoint.
RUN pip install --break-system-packages --no-cache-dir \
    python-docx==1.1.2 \
    openpyxl==3.1.5 \
    python-pptx==1.0.2

# The mc CLI is COPIED from the canonical source (scripts/mc-cli/, materialised
# as ./mc-cli by scripts/build-agent-images.sh) so the lifecycle contract
# (`mc ack` / `mc finish` / `mc blocked`) is byte-identical to every other agent.
# It is STDLIB-ONLY (urllib): no `pip install` — just chmod + symlink the
# launcher, which adds its own dir to sys.path to import the mc_cli package.
# Mirrors mc-agent-base exactly.
COPY --chown=agent:agent mc-cli /home/agent/.mc-cli
RUN chmod +x /home/agent/.mc-cli/mc \
    && ln -sf /home/agent/.mc-cli/mc /usr/local/bin/mc

# The bridge driver + native-TUI hook + launcher + forked recycler + entrypoint.
# context_detect.py (CTX-01 follow-up part 2): harness-aware context%-scraper,
# hand-maintained duplicate of scripts/context_detect.py (byte-identity
# checked by backend/tests/test_context_detect_equivalence.py) — must sit NEXT
# TO bridge.py so that `import context_detect` (no package, no path
# setup) finds the executing script's directory.
COPY bridge.py            /opt/omp-bridge/bridge.py
COPY acp_client.py        /opt/omp-bridge/acp_client.py
COPY acp_chat_events.py   /opt/omp-bridge/acp_chat_events.py
COPY acp_chat.py          /opt/omp-bridge/acp_chat.py
COPY acp_chat_pool.py     /opt/omp-bridge/acp_chat_pool.py
COPY acp_chat_delivery.py /opt/omp-bridge/acp_chat_delivery.py
# The chat's title, asked of omp once (acp_chat_title.py); acp_chat.py imports it at start.
COPY acp_chat_title.py    /opt/omp-bridge/acp_chat_title.py
# The chat journal (ADR-117 §6): off unless OMP_ACP_CHAT_JOURNAL is on, but
# acp_chat.py imports the modules at start either way. mc-chat-ext.mjs is the
# omp extension that reports omp's own entry ids; loaded with the journal only.
COPY acp_chat_journal.py  /opt/omp-bridge/acp_chat_journal.py
COPY acp_journal_mapper.py /opt/omp-bridge/acp_journal_mapper.py
COPY chat_journal.py      /opt/omp-bridge/chat_journal.py
COPY chat_session_lock.py /opt/omp-bridge/chat_session_lock.py
COPY mc-chat-ext.mjs      /opt/omp-bridge/mc-chat-ext.mjs
# sink_migration.py (S1-R3): acp_chat.py imports it at start — moves MC's old
# display copies into <folder>/.mc/. Without this line the chat daemon does not
# start (tests/test_dockerfile_copies_modules.py guards every such import).
COPY sink_migration.py    /opt/omp-bridge/sink_migration.py
# model_errors.py (S1-R6): bridge.py AND acp_chat.py import it at start — the
# "model is not answering" rule. Without this line neither the task driver
# nor the chat daemon starts.
COPY model_errors.py      /opt/omp-bridge/model_errors.py
COPY acp_model.py         /opt/omp-bridge/acp_model.py
# Former model ids as aliases of the current endpoint (acp_chat heals a
# session/load omp refuses on a gone model; render-omp-config.sh writes them).
COPY model_alias.py       /opt/omp-bridge/model_alias.py
COPY acp_chat_ctl.py      /opt/omp-bridge/acp_chat_ctl.py
COPY context_detect.py    /opt/omp-bridge/context_detect.py
COPY turn-end-hook.mjs    /opt/omp-bridge/turn-end-hook.mjs
# guard-hook.mjs + guards/: the lesson guards (tools/guards, synced into this
# context by scripts/build-agent-images.sh) on every omp bash call.
COPY guard-hook.mjs       /opt/omp-bridge/guard-hook.mjs
COPY guards/              /opt/omp-bridge/guards/
COPY launch-omp.sh        /opt/omp-bridge/launch-omp.sh
# render-omp-config.sh (ADR-078): writes models.yml + omp.env. The entrypoint
# calls it at start; MC calls it in the RUNNING container via
# `docker exec <container> render-omp-config.sh` when a different model starts
# behind the box URL — this replaces the container restart. That is why it is
# ALSO symlinked into PATH: `docker exec` does not start a login shell and
# only resolves absolute paths or PATH entries.
COPY render-omp-config.sh /opt/omp-bridge/render-omp-config.sh
COPY cdp-relay.sh         /opt/omp-bridge/cdp-relay.sh
# cdp_relay.py: the attributing relay cdp-relay.sh starts instead of socat
# when cdp-gateway is the target — prefixes every CDP request with
# /a/<slug> so the operator's per-agent browser panel knows whose tab it is.
COPY cdp_relay.py         /opt/omp-bridge/cdp_relay.py
COPY sigforward.sh        /opt/omp-bridge/sigforward.sh
COPY place_check.py       /opt/omp-bridge/place_check.py
COPY place_settings.py    /opt/omp-bridge/place_settings.py
COPY entrypoint.sh        /usr/local/bin/entrypoint.sh
COPY place-entrypoint.sh  /usr/local/bin/place-entrypoint
# mc install (ADR-121 §8): the root script MC starts, and sudo/apt/apt-get
# for the agent that send an install to `mc install` (only where MC_PLACE=1).
COPY place-install.sh     /usr/local/lib/mc-place/install
COPY place-sudo.sh        /usr/local/lib/mc-place/sudo
COPY omp-recycler.sh      /usr/local/bin/omp-recycler.sh
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/omp-recycler.sh \
        /opt/omp-bridge/sigforward.sh /opt/omp-bridge/launch-omp.sh /opt/omp-bridge/render-omp-config.sh \
        /opt/omp-bridge/cdp-relay.sh \
        /opt/omp-bridge/cdp_relay.py \
    && chmod 755 /usr/local/bin/place-entrypoint /opt/omp-bridge/place_check.py \
        /usr/local/lib/mc-place/install /usr/local/lib/mc-place/sudo \
    && for c in sudo apt apt-get; do ln -sf /usr/local/lib/mc-place/sudo "/usr/local/bin/$c"; done \
    && ln -sf /opt/omp-bridge/launch-omp.sh /usr/local/bin/launch-omp.sh \
    && ln -sf /opt/omp-bridge/render-omp-config.sh /usr/local/bin/render-omp-config.sh

USER agent
WORKDIR /home/agent

# omp config dir (isolated per container; auth comes from bootstrap at runtime).
# With OMP_PROFILE set, models.yml is read from
# $HOME/.omp/profiles/mc-agent/agent/models.yml — the entrypoint renders it there.
ENV HOME=/home/agent \
    OMP_HOME=/home/agent/.omp \
    PI_CODING_AGENT_DIR=/home/agent/.omp/agent \
    OMP_PROFILE=mc-agent
RUN mkdir -p /home/agent/.omp/profiles/mc-agent/agent

# Health-check anchor (ADR-049): Window 0 now runs the native omp TUI, so its
# readiness anchor is the TUI chat glyph (`╭─` / `❯`) in the visible pane — the
# same anchor every interactive agent uses — NOT the OMP_BRIDGE_READY sentinel
# (which the headless design printed into Window 0). The bridge still prints
# OMP_BRIDGE_READY, but into Window 1. See ADR-049 §5 for the one-line backend
# ready_signals follow-up this implies.
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
