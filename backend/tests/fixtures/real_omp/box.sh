#!/bin/sh
# box.sh setup | daemon | kill: one omp with the scripted model, and MC's chat daemon from /src.
export HOME=/tmp/box OMP_HOME=/tmp/box/.omp OMP_PROFILE=mc-agent OMP_MODEL_SELECTOR=mc-openai/fake
export PI_CODING_AGENT_DIR=$OMP_HOME/profiles/mc-agent/agent
case "$1" in
setup)
    mkdir -p "$PI_CODING_AGENT_DIR" /workspace/chat
    cat > "$PI_CODING_AGENT_DIR/models.yml" <<'Y'
providers:
  mc-openai:
    name: fake
    baseUrl: http://127.0.0.1:8901/v1
    api: openai-completions
    auth: none
    models:
      - {id: fake, name: fake, contextWindow: 200000, maxTokens: 8000, input: [text], reasoning: true}
      - {id: other, name: other, contextWindow: 200000, maxTokens: 8000, input: [text], reasoning: true}
Y
    [ "$2" = asks ] && { echo ask > /tmp/permissions; printf 'tools: {approvalMode: write}\n' >> "$PI_CODING_AGENT_DIR/config.yml"; }
    printf 'modelRoles: {default: mc-openai/fake, smol: mc-openai/fake, tiny: mc-openai/fake, task: mc-openai/fake}\nstartup: {setupWizard: false}\nsetupVersion: 1\n' \
        >> "$PI_CODING_AGENT_DIR/config.yml" ;;
daemon)
    export OMP_ACP_CHAT_JOURNAL=1 OMP_ACP_PERMISSIONS=$(cat /tmp/permissions 2>/dev/null || echo yolo) OMP_ACP_CWD=/workspace/chat OMP_ACP_CHAT_SOCKET=/tmp/chat.sock
    export MC_API_URL=http://127.0.0.1:8902 MC_AGENT_TOKEN=x
    export OMP_CHAT_EXT_FILE=/src/mc-chat-ext.mjs
    cd /src && exec python3 acp_chat.py --serve 2>/tmp/daemon.log ;;
kill) pkill -9 -f acp_chat.py; pkill -9 omp; sleep .3; rm -f /tmp/chat.sock ;;
heard) cat "$PI_CODING_AGENT_DIR"/sessions/*/*.jsonl 2>/dev/null | grep -c '"role":"user"' ;;
esac
