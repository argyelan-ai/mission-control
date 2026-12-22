# syntax=docker/dockerfile:1
# The sealed omp place (ADR-110 PR 5): the fleet's omp image made sealed the
# way docker/mc-sealed/Dockerfile.probe prescribes (forwarder, seal check,
# profile + vectors, manifest, entrypoint, label), plus
#   - the place check as the manifest's harness_check (place_check.py: omp
#     version, offline model settings, one MCP server, pins, provider lock
#     read-back, gate self-test, and the live gate probe gate_probe.py: the
#     real omp against a loopback stand-in model, a built-in tool must be
#     blocked by the gate) and the ACP session probe acp_probe.py (the real
#     `omp acp` opened the way the chat daemon opens it must offer the model
#     exactly the catalog's MC tools, no built-in tool, and its own prompt),
#   - the place's own system prompt (system-prompt.md, ADR-110 7a), pinned
#     by sha256 in pins.json; acp_client's sealed branch passes it to
#     `omp acp --system-prompt=` together with --no-tools (OMP_SEAL_SYSTEM_PROMPT),
#   - the tool gate (seal-gate.mjs) with its generated allow list,
#   - mc-mcp with the tool catalog beside it,
#   - the bridge files a sealed place needs, taken from this checkout so the
#     fleet image does not have to be rebuilt first (acp_client.py carries the
#     sealed hook branch, acp_chat.py the tmpfs socket),
#   - uid/gid 10001 for the agent user (never root, never the fleet's uid).
#
# Build it with scripts/build-agent-images.sh sealed-omp (it passes the named
# contexts); by hand:
#
#   docker build -f docker/mc-sealed/omp/Dockerfile \
#     --build-context sealed=docker/mc-sealed \
#     --build-context egress=backend/app/egress_proxy \
#     --build-context bridge=docker/omp-bridge \
#     --build-context scripts=scripts \
#     -t mc-sealed-omp:latest docker/mc-sealed/omp
ARG OMP_BASE_IMAGE=mc-omp-agent:latest
FROM ${OMP_BASE_IMAGE}

USER root
# Exact pins, the backend's lock (backend/requirements.lock; a test holds them equal).
RUN pip3 install --no-cache-dir --break-system-packages "fastmcp==3.4.4" "httpx==0.28.1" \
    && groupmod -g 10001 agent \
    && usermod -u 10001 -g 10001 agent \
    && mkdir -p /home/agent/.omp/profiles/mc-agent/agent /work \
    && chown -R 10001:10001 /home/agent /work \
    && mkdir -m 0755 -p /opt/mc-seal/omp/tool_catalogs /etc/mc-seal

# sealed: matrix source, manifest, check, forwarder entrypoint, label
COPY --from=egress profiles/sealed.reader.json /opt/mc-seal/profile.json
COPY --from=egress vectors/sealed.reader.json /opt/mc-seal/vectors.json
COPY manifest.json /etc/mc-seal/manifest.json
COPY --from=sealed --chmod=755 seal_check.py /usr/local/bin/seal-check
COPY --from=sealed --chmod=755 seal-entrypoint.sh /usr/local/bin/seal-entrypoint

# the place: check, pins, gate, mc-mcp + catalog, heartbeat, run script
COPY --chmod=444 pins.json gate-names.json seal-gate.mjs gate-selftest.mjs system-prompt.md /opt/mc-seal/omp/
COPY --chmod=755 harness_check.py place_check.py gate_probe.py acp_probe.py sealed_heartbeat.py sealed-run.sh /opt/mc-seal/omp/
COPY --from=scripts --chmod=444 mc-mcp.py /opt/mc-seal/omp/mc-mcp.py
COPY --from=egress --chmod=444 tool_catalogs/sealed.reader.json /opt/mc-seal/omp/tool_catalogs/sealed.reader.json
COPY --from=bridge --chmod=644 acp_client.py acp_chat.py acp_chat_delivery.py acp_chat_journal.py acp_journal_mapper.py chat_journal.py chat_session_lock.py model_alias.py /opt/omp-bridge/
# render-omp-config.sh carries OMP_THINKING_OFF (the place's thinking switch).
COPY --from=bridge --chmod=755 render-omp-config.sh /opt/omp-bridge/render-omp-config.sh

# The pins were measured on one omp version: refuse to build on another.
# (omp prints `omp/18.14.2`: compare the x.y.z tokens, not whitespace words.)
RUN python3 -c "import json,re,subprocess,sys; pin=json.load(open('/opt/mc-seal/omp/pins.json'))['omp_version']; p=subprocess.run(['omp','--version'],capture_output=True,text=True); out=p.stdout+p.stderr; sys.exit(0 if pin in re.findall(r'(?<![0-9.])[0-9]+[.][0-9]+[.][0-9]+(?![0-9.])', out) else 'omp version differs from pins.json: '+out.strip()[:80])"

LABEL mc.seal="1" mc.seal.harness="omp"
# OMP_MCP_STARTUP_TIMEOUT_MS: in ACP mode omp waits only 250 ms for the
# session's MCP servers before session/new answers (mcp.startupTimeoutMs is
# not read there); mc-mcp needs about 0.4 s, so the first turn of every new
# chat ran without the MC tools. 15000 = the pinned mcp.startupTimeoutMs.
ENV HOME=/home/agent \
    OMP_HOME=/home/agent/.omp \
    OMP_PROFILE=mc-agent \
    OMP_DEFAULT_CWD=/work \
    OMP_ACP_CHAT_SOCKET=/tmp/acp-chat.sock \
    OMP_SEAL_GATE_HOOK=/opt/mc-seal/omp/seal-gate.mjs \
    OMP_SEAL_SYSTEM_PROMPT=/opt/mc-seal/omp/system-prompt.md \
    OMP_MCP_STARTUP_TIMEOUT_MS=15000 \
    OMP_BROWSER_CDP_TARGET=off
USER 10001:10001
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/seal-entrypoint"]
CMD ["/opt/mc-seal/omp/sealed-run.sh"]
