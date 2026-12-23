#!/bin/sh
# Inside the agent's container: setup | model | daemon | ready | kill | heard.
# As backend/tests/fixtures/real_omp/box.sh, but its folders are where MC looks.
export HOME=/tmp/box OMP_HOME=/tmp/box/.omp OMP_PROFILE=mc-agent OMP_MODEL_SELECTOR=mc-openai/fake
export PI_CODING_AGENT_DIR=$OMP_HOME/profiles/mc-agent/agent OMP_ACP_CHAT_SOCKET=/shared/chat.sock
SESSIONS=/shared/home/.mc/agents/stand/omp-sessions
case "$1" in
setup)
    mkdir -p "$PI_CODING_AGENT_DIR" /workspace/chat "$SESSIONS"
    ln -sfn "$SESSIONS" "$PI_CODING_AGENT_DIR/sessions"
    cat > "$PI_CODING_AGENT_DIR/models.yml" <<'Y'
providers:
  mc-openai:
    name: fake
    baseUrl: http://127.0.0.1:8901/v1
    api: openai-completions
    auth: none
    models:
      - {id: fake, name: fake, contextWindow: 200000, maxTokens: 8000, input: [text, image]}
Y
    printf 'modelRoles: {default: mc-openai/fake, smol: mc-openai/fake, tiny: mc-openai/fake, task: mc-openai/fake}\nstartup: {setupWizard: false}\nsetupVersion: 1\n' \
        > "$PI_CODING_AGENT_DIR/config.yml" ;;
model) exec python3 /stand/model.py 2>/tmp/model.log ;;
daemon)
    export OMP_ACP_CHAT_JOURNAL=1 OMP_ACP_PERMISSIONS=yolo OMP_ACP_CWD=/workspace/chat OMP_CHAT_EXT_FILE=/src/mc-chat-ext.mjs
    export MC_API_URL=http://backend:8000 MC_AGENT_TOKEN=$(cat /shared/agent.token)
    cd /src && exec python3 acp_chat.py --serve 2>>/tmp/daemon.log ;;
ready)
    said=$(python3 /src/acp_chat_ctl.py state)
    case "$said" in *'"opening": true'*) exit 1 ;; *'"ok": true'*) ;; *) exit 1 ;; esac ;;
state) python3 /src/acp_chat_ctl.py state ;;
kill) pkill -9 -f acp_chat.py; pkill -9 omp; sleep .3; rm -f "$OMP_ACP_CHAT_SOCKET" ;;
heard) # of one chat, or of the agent's own
    session=$(python3 - "$SESSIONS" "${2:-}" <<'PY'
import glob, json, sys
root, chat = sys.argv[1:]
files = glob.glob(f"{root}/*/.mc/chats/{chat}/acp-chat-state.json") if chat else glob.glob(f"{root}/*/acp-chat-state.json")
print(json.load(open(files[0]))["sessionId"] if files else "none")
PY
    )
    cat "$SESSIONS"/*/*"$session"*.jsonl 2>/dev/null | grep -c '"role":"user"' || true ;;
esac
