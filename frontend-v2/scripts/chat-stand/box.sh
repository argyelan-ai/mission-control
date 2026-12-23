#!/bin/sh
# Inside the agent's container: setup | model | daemon | ready | kill | heard | weather <fast|slow> | freeze <all|omp> | thaw
# | permissions <ask|yolo> | slow <seconds> | broken <yes|> | said <chat> <origin> <text>.
# As backend/tests/fixtures/real_omp/box.sh, but its folders are where MC looks.
export HOME=/tmp/box OMP_HOME=/tmp/box/.omp OMP_PROFILE=mc-agent OMP_MODEL_SELECTOR=mc-openai/fake
[ -z "${STAND_MODEL_NAME:-}" ] || OMP_MODEL_SELECTOR=mc-openai/$STAND_MODEL_NAME
export PI_CODING_AGENT_DIR=$OMP_HOME/profiles/mc-agent/agent OMP_ACP_CHAT_SOCKET=/shared/chat.sock
SESSIONS=/shared/home/.mc/agents/stand/omp-sessions
case "$1" in
setup)
    mkdir -p "$PI_CODING_AGENT_DIR" /workspace/chat "$SESSIONS"
    # In front of omp: it can take its time to start (`slow`), or not start at all (`broken`).
    mkdir -p /tmp/bin && printf '#!/bin/sh\n[ -s /tmp/broken ] && exit 1\n[ -s /tmp/slow ] && sleep "$(cat /tmp/slow)"\nexec %s "$@"\n' "$(command -v omp)" > /tmp/bin/omp
    # The way a permission is asked for outside the chat. Here nobody ever answers.
    cat > /tmp/bin/mc <<'N'
#!/bin/sh
[ "$1" = thread ] && echo '{"messages": [{"seq": 1}]}'
exit 0
N
    chmod +x /tmp/bin/omp /tmp/bin/mc; echo yolo > /tmp/permissions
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
    # A real one, through the relay: written down as MC does it for a local model
    # (`render-omp-config.sh`). The box knows neither its address nor a key.
    if [ -n "${STAND_MODEL_NAME:-}" ]; then
        cat > "$PI_CODING_AGENT_DIR/models.yml" <<Y
providers:
  mc-openai:
    name: MC OpenAI-compatible endpoint
    baseUrl: http://model:8000/v1
    api: openai-completions
    auth: none
    models:
      - {id: "$STAND_MODEL_NAME", name: "$STAND_MODEL_NAME", reasoning: true, contextWindow: ${STAND_MODEL_CONTEXT:-262144}, maxTokens: 32768}
Y
    fi
    model=${STAND_MODEL_NAME:-fake}
    printf "modelRoles: {default: mc-openai/$model, smol: mc-openai/$model, tiny: mc-openai/$model, task: mc-openai/$model}\nstartup: {setupWizard: false}\nsetupVersion: 1\n" \
        > "$PI_CODING_AGENT_DIR/config.yml" ;;
model) exec python3 /stand/model.py 2>/tmp/model.log ;;
daemon)
    export OMP_ACP_CHAT_JOURNAL=1 OMP_ACP_PERMISSIONS=$(cat /tmp/permissions) OMP_ACP_CWD=/workspace/chat OMP_CHAT_EXT_FILE=/src/mc-chat-ext.mjs
    export PATH=/tmp/bin:$PATH MC_API_URL=http://backend:8000 MC_AGENT_TOKEN=$(cat /shared/agent.token)
    cd /src && exec python3 acp_chat.py --serve 2>>/tmp/daemon.log ;;
permissions) # what omp asks for, and what the daemon answers by itself; counts from its next start
    echo "$2" > /tmp/permissions; config="$PI_CODING_AGENT_DIR/config.yml"
    sed -i '/^tools:/d' "$config"; [ "$2" = yolo ] || echo 'tools: {approvalMode: write}' >> "$config" ;;
slow) printf %s "$2" > /tmp/slow ;;
broken) # what runs ends, and nothing starts any more
    printf %s "$2" > /tmp/broken; [ -z "$2" ] || pkill -9 omp ;;
said) # a message of the agent's own programs (a wake-up, a handoff), as they put it in; `operator` = nobody has a record of it
    python3 /src/acp_chat_ctl.py prompt --json "$(python3 -c 'import json, sys; print(json.dumps({"chatId": sys.argv[1], "origin": sys.argv[2], "text": sys.argv[3]}))' "$2" "$3" "$4")" ;;
build) printf %s "$2" > /tmp/build ;; # fast: a build that runs ends now
weather) # the files as they are before the agent mends them, and whether the build ends
    mkdir -p /tmp/bin /workspace/chat/src/components && cd /workspace/chat && printf %s "$2" > /tmp/build
    cat > /tmp/bin/npm <<'N'
#!/bin/sh
case "$1" in
test) printf '✓ src/components/Forecast.test.tsx (6 tests)\n✓ src/api/weather.test.ts (17 tests)\nTests  23 passed (23)\n' ;;
*) while [ "$(cat /tmp/build)" = slow ]; do sleep .3; done; printf '✓ 412 modules transformed.\n✓ built in 8.4s\n' ;;
esac
N
    chmod +x /tmp/bin/npm
    python3 - <<'P'
from pathlib import Path
line = lambda n: "\n".join(f"// line {i}" for i in range(1, n + 1))
Path("src/components/Forecast.tsx").write_text(line(40) + """
    <div className="forecast-now">
      <span className="temp">{temp}°</span>
      <span className="temp sm:hidden">{temp}°</span>
      <Conditions code={data.code} />
    </div>
""")
Path("src/components/Forecast.test.tsx").write_text(line(12) + "\nit('shows {temp}° once', () => {});\n")
Path("src/Summary.tsx").write_text("export const Summary = () => <b>{temp}°</b>;\nexport const Small = () => <i>{temp}°</i>;\n")
P
    ;;
files) # one in the chat's folder and one outside of it
    mkdir -p /workspace/chat/docs && printf 'secret one\nsecret two\nsecret three\n' > /workspace/chat/docs/limits.md
    printf 'secret four\nsecret five\n' > /workspace/outside.md ;;
ready)
    said=$(python3 /src/acp_chat_ctl.py state)
    case "$said" in *'"opening": true'*) exit 1 ;; *'"ok": true'*) ;; *) exit 1 ;; esac ;;
state) python3 /src/acp_chat_ctl.py state ;;
kill) pkill -9 -f acp_chat.py; pkill -9 omp; sleep .3; rm -f "$OMP_ACP_CHAT_SOCKET" ;;
freeze) # they are there and say nothing: all of it, or only the program the daemon started
    pkill -STOP omp; [ "$2" = omp ] || pkill -STOP -f acp_chat.py ;;
thaw) pkill -CONT -f acp_chat.py; pkill -CONT omp ;;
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
