#!/usr/bin/env bash
# docker/omp-bridge/render-omp-config.sh — write omp's model configuration
# (ADR-078, "reload instead of restart").
#
# WHY THIS FILE EXISTS
# --------------------
# Until 2026-09-05 only the entrypoint rendered `models.yml` and `omp.env`. If
# the model behind the box URL changed (recipe switch), MC had to restart the
# whole container (`runtime_propagation._sync_one` → `docker restart`) —
# with a 60 s health deadline per agent, trust dialog and rollback path. With
# a single agent that was costly; now that all agents of a box hang off the
# SAME slot row, it would be a quarter of an hour of downtime per switch.
#
# The restart is not needed: `launch-omp.sh` re-reads `omp.env` on EVERY
# window respawn, and the bridge respawns window 0 for every task.
# So it is enough to rewrite the files inside the running container:
#
#     docker exec <container> render-omp-config.sh
#
# The next task then runs on the new model — no restart, no health
# deadline, no lost session.
#
# Usage
# -----
#   render-omp-config.sh                 # fetch fresh values from MC, then render
#   render-omp-config.sh --no-bootstrap  # take values from the environment
#                                        # (this is how the entrypoint calls it —
#                                        #  it has already done the bootstrap)
#   render-omp-config.sh --wait <sec>    # wait up to <sec> for a model
#
# Exit code: 0 = rendered. 1 = no model received (after the wait time ran out).
set -eu

# ── Argumente ────────────────────────────────────────────────────────────────
DO_BOOTSTRAP=1
# Default wait 0: a `docker exec` should answer quickly or fail honestly.
# The entrypoint passes its own, long wait time.
WAIT_SECONDS=0
WAIT_STEP=20

while [ $# -gt 0 ]; do
    case "$1" in
        --no-bootstrap) DO_BOOTSTRAP=0 ;;
        --wait) shift; WAIT_SECONDS="${1:-0}" ;;
        *) echo "[render-omp-config] unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

HOME="${HOME:-/home/agent}"
OMP_PROFILE="${OMP_PROFILE:-mc-agent}"
OMP_HOME="${OMP_HOME:-${HOME}/.omp}"
OMP_ENV_FILE="${OMP_ENV_FILE:-${OMP_HOME}/omp.env}"
MODELS_DIR="${HOME}/.omp/profiles/${OMP_PROFILE}/agent"

# ── Atomic write (fix 2026-10-19) ────────────────────────────────────────────
# `cat > file` truncates the file first and fills it afterwards. A reader in
# that gap (acp_model.read_env_file on EVERY ACP session, launch-omp.sh
# when sourcing) saw a half-written file — if OMP_MODEL_SELECTOR was missing
# from it, the old value from the process environment silently won (incident
# 2026-10-19). And `chmod 600` only came AFTER the write: a new file holding
# the API key briefly sat there with 644.
#
# Hence: temp file in the SAME directory (mv stays a rename on the same
# filesystem), set the mode, then ONE `mv`. Readers see either the old
# or the new file, never a half one.
#
# WARNING mounts: if one of these files is ever mounted into the container
# INDIVIDUALLY (bind mount of a single file), `mv` would break the mount — the
# container would see the new file, the host would keep the old one. Today
# omp.env and models.yml live in the container filesystem (docker inspect,
# 2026-10-19). The guard below detects a single-file mount (mountinfo) and
# then writes in place, with a warning.
_MOUNTINFO="${OMP_RENDER_MOUNTINFO:-/proc/self/mountinfo}"
_is_mount_target() {
    [ -r "$_MOUNTINFO" ] || return 1
    awk -v p="$1" '$5 == p { found = 1 } END { exit found ? 0 : 1 }' "$_MOUNTINFO"
}

# _atomic_write <target> <mode>   — content comes on stdin.
_atomic_write() {
    _aw_target="$1"
    _aw_mode="$2"
    if _is_mount_target "$_aw_target"; then
        echo "[render-omp-config] WARN: ${_aw_target} is mounted individually — writing in place (not atomic), mv would break the mount" >&2
        ( umask 077; cat > "$_aw_target" )
        chmod "$_aw_mode" "$_aw_target"
        return 0
    fi
    _aw_tmp=$(umask 077; mktemp "${_aw_target}.XXXXXX")
    if ! cat > "$_aw_tmp"; then
        rm -f "$_aw_tmp"
        return 1
    fi
    chmod "$_aw_mode" "$_aw_tmp"
    mv -f "$_aw_tmp" "$_aw_target"
}

# ── Fetch values from MC ─────────────────────────────────────────────────────
# Exactly the keys that describe the model. This script does NOT touch tokens
# (MC_AGENT_TOKEN, GH_TOKEN) — they belong to the entrypoint, and a reload
# must not disturb the running login.
#
# The call needs the bootstrap secret in the header: `/internal/bootstrap`
# requires `Authorization: Bearer <INTERNAL_BOOTSTRAP_SECRET>`, otherwise 401
# (backend/app/routers/internal.py::_check_bootstrap_secret). Until 2026-09-06
# the header was missing here — every reload ended with "no model known", and
# MC restarted the container as a fallback. That is why the HTTP code is now
# also in the error text: 401 means "secret", not "model".
fetch_bootstrap() {
    _url="${MC_API_URL:-http://backend:8000}/api/v1/internal/bootstrap?agent_name=${AGENT_NAME:-}"
    _body="/tmp/.render-omp-bootstrap-$$.json"
    # umask 077: the response contains the API key.
    _code=$(umask 077; curl -s -o "$_body" -w '%{http_code}' --max-time 5 \
        -H "Authorization: Bearer ${INTERNAL_BOOTSTRAP_SECRET:-}" \
        "$_url" 2>/dev/null) || _code=""
    [ -n "$_code" ] || _code="000"
    if [ "$_code" != "200" ]; then
        echo "[render-omp-config] bootstrap HTTP ${_code} — 401/403 means: INTERNAL_BOOTSTRAP_SECRET is missing or does not match the backend; 000 means: backend not reachable" >&2
        rm -f "$_body"
        return 1
    fi
    _response=$(cat "$_body" 2>/dev/null)
    rm -f "$_body"
    [ -n "$_response" ] || return 1
    _exports=$(printf '%s' "$_response" | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
    for k in ("OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY",
              "OMP_CONTEXT_WINDOW", "OMP_MAX_TOKENS", "OMP_THINKING_BUDGET",
              "OMP_MODEL_INPUT", "OMP_IMAGE_COUNT_BUDGET"):
        v = d.get(k)
        if v not in (None, ""):
            print(f"{k}={v}")
except Exception:
    sys.exit(1)
' 2>/dev/null) || return 1
    [ -n "$_exports" ] || return 1
    # MC sends the thinking cap empty for a runtime without one (cloud,
    # non-reasoning) and the loop above skips empty values. Bootstrap is the
    # truth for a reload: drop any cap still in this shell, so a switch onto
    # such a runtime does not keep the previous runtime's cap.
    unset OMP_THINKING_BUDGET
    while IFS= read -r _line; do
        [ -n "$_line" ] || continue
        export "${_line%%=*}=${_line#*=}"
    done <<EOF
$_exports
EOF
    return 0
}

if [ "$DO_BOOTSTRAP" = "1" ]; then
    _waited=0
    while true; do
        if fetch_bootstrap && [ -n "${OPENAI_BASE_URL:-}" ] && [ -n "${OPENAI_MODEL:-}" ]; then
            break
        fi
        if [ "$_waited" -ge "$WAIT_SECONDS" ]; then
            break
        fi
        echo "[render-omp-config] waiting for a model from MC (${_waited}s/${WAIT_SECONDS}s)…" >&2
        sleep "$WAIT_STEP"
        _waited=$((_waited + WAIT_STEP))
    done
fi

# ── Keep the login ───────────────────────────────────────────────────────────
# `docker exec` only sees the environment the container was STARTED with —
# so not the OPENAI_API_KEY the entrypoint fetches from the bootstrap at
# runtime. If it is already in omp.env, we take it over: a reload switches
# the model, it must not throw away the running login.
if [ -z "${OPENAI_API_KEY:-}" ] && [ -f "$OMP_ENV_FILE" ]; then
    _existing_key=$(sed -n 's/^OPENAI_API_KEY=//p' "$OMP_ENV_FILE" | head -n 1)
    if [ -n "$_existing_key" ] && [ "$_existing_key" != "sk-noauth" ]; then
        OPENAI_API_KEY="$_existing_key"
        export OPENAI_API_KEY
    fi
fi

if [ -z "${OPENAI_BASE_URL:-}" ] || [ -z "${OPENAI_MODEL:-}" ]; then
    echo "[render-omp-config] no model known (OPENAI_BASE_URL/OPENAI_MODEL empty)" >&2
    exit 1
fi

_BASE_URL="${OPENAI_BASE_URL}"
_MODEL="${OPENAI_MODEL}"
OMP_MODEL_SELECTOR="mc-openai/${_MODEL}"

# ── Vision capability (W3, 2026-09-06) ───────────────────────────────────────
# MC delivers OMP_MODEL_INPUT as a comma list ("text" or "text,image") from
# runtimes.supports_vision (build_runtime_env). Verified live on the omp binary
# (/usr/local/bin/omp, grep): if "image" is missing from the active model's
# input list, omp searches across ALL registered models for an
# image-capable one — including a built-in, never-configured default
# provider, which then runs into "401 Incorrect API key provided: sk-noauth"
# against api.openai.com instead of our box. Default "text" (no flag
# set = old runtimes without the field) keeps the safe state.
_SUPPORTS_VISION=0
case ",${OMP_MODEL_INPUT:-text}," in
    *,image,*) _SUPPORTS_VISION=1 ;;
esac
if [ "$_SUPPORTS_VISION" = "1" ]; then
    _MODEL_INPUT_YAML="[text, image]"
else
    _MODEL_INPUT_YAML="[text]"
fi
# Image count (omp 18.11.3+, models.yml `imageCountBudget`): omp caps the
# images one request carries per provider, and a provider no catalog rule
# names — mc-openai — gets 5. From the 6th screenshot on omp drops the oldest
# image every turn, so the request history changes mid-way and the engine's
# prefix (KV) cache misses: every later screenshot turn prefills the whole
# history again. 200 is the budget omp's own catalog gives openai and google;
# an engine that takes fewer images per prompt (vLLM --limit-mm-per-prompt)
# sets OMP_IMAGE_COUNT_BUDGET to its own limit. omp sets no byte cap for a
# host its catalog does not know, so the context window stays the real limit.
# Vision runtimes only: a text runtime sends no images (images.blockImages,
# below). A value omp rejects turns off every custom provider (mc-openai
# included), so anything but a positive integer falls back to 200, loudly.
_IMAGE_BUDGET_YAML=""
if [ "$_SUPPORTS_VISION" = "1" ]; then
    _IMAGE_BUDGET="${OMP_IMAGE_COUNT_BUDGET:-200}"
    case "$_IMAGE_BUDGET" in
        ''|*[!0-9]*|0*)
            echo "[render-omp-config] WARN: OMP_IMAGE_COUNT_BUDGET='${_IMAGE_BUDGET}' is not a positive integer — using 200" >&2
            _IMAGE_BUDGET=200 ;;
    esac
    _IMAGE_BUDGET_YAML=$(printf '\n        imageCountBudget: %s' "$_IMAGE_BUDGET")
fi

# ── models.yml ───────────────────────────────────────────────────────────────
# omp resolves models PROFILE-FIRST: with OMP_PROFILE=mc-agent it reads
# $HOME/.omp/profiles/mc-agent/agent/models.yml. The built-in `openai`
# provider does not find a vLLM-served model from OPENAI_BASE_URL on its
# own — so models.yml is mandatory, not optional.
mkdir -p "$MODELS_DIR"
if [ -n "${OPENAI_API_KEY:-}" ]; then
    _AUTH_LINE="    apiKey: ${OPENAI_API_KEY}"
else
    _AUTH_LINE="    auth: none"
fi
# name = the model id: omp reports it in ACP configOptions and the composer
# chip shows it (a fixed placeholder until 19.10.2026). Same plain form as the
# id line, so any id that parses there parses as the name. (No comment inside
# the heredoc below: it is unquoted, backticks there would run as commands.)
# contextWindow + maxTokens: MC decides both from the runtime row
# (backend/app/routers/internal.py, omp_max_output_tokens). maxTokens follows
# the window: local models an eighth of it, at most 131072; cloud endpoints at
# most 32768. Do not cap or recompute it here, or the two places drift. The
# 262144/32768 fallback applies only when MC knows no window for the runtime:
# unknown model, so the cautious old pair, never a guessed larger budget.
# Thinking cap (backend/app/routers/internal.py, omp_thinking_budget): omp
# 18.10.1 sends a model's compat.extraBody verbatim on every request, at every
# thinking level (checked in a throwaway container). Engines that know
# `thinking_budget` close the think block and still answer; self-hosted
# engines that do not know it ignore it. MC sends it only for local reasoning
# runtimes. Anything but a positive integer means: no block, no field.
_COMPAT_YAML=""
case "${OMP_THINKING_BUDGET:-}" in
    ""|*[!0-9]*|??????????*) ;;  # empty, not a number, or absurdly long
    *)
        if [ "$((10#${OMP_THINKING_BUDGET}))" -gt 0 ]; then
            _COMPAT_YAML=$(printf '\n        compat:\n          extraBody:\n            thinking_budget: %d' "$((10#${OMP_THINKING_BUDGET}))")
        fi
        ;;
esac
# Thinking off (ADR-110 §10, a sealed place's default): OMP_THINKING_OFF=1
# sends chat_template_kwargs.enable_thinking=false on every request — the
# per-request switch vLLM/SGLang chat templates read (omp's own thinking
# level "off" only sends reasoning_effort "minimal", which such a server
# ignores). Wins over a thinking cap: an off switch with a budget beside it
# would be two answers to one question. Only the exact value 1 turns it on.
if [ "${OMP_THINKING_OFF:-}" = "1" ]; then
    _COMPAT_YAML=$(printf '\n        compat:\n          extraBody:\n            chat_template_kwargs:\n              enable_thinking: false')
fi
# Former models as aliases (17.12.2026, docker/omp-bridge/model_alias.py):
# omp restores a loaded session on the model it last ran and refuses the
# load when models.yml no longer names it ("Could not restore model
# mc-openai/<id>", omp 18.14.2; --model does not help). After a runtime
# switch every chat and task session of the old model was unloadable. So
# every MC model id the agent's omp sessions ran on (their model_change
# lines; MC's own copies in .mc/ are not omp's) plus the ids the chat daemon
# healed (model-aliases) become entries of THIS endpoint with the current
# limits. The chat daemon pins the runtime's model right after the load and
# never offers an alias. Derived from the mounted sessions on every render,
# so restarts and recreates keep them. Ids outside _ALIAS_ID_RE are skipped
# (YAML-safe, the same set as model_alias.ID_PATTERN).
# Only omp's own TOP-LEVEL model_change lines count (a line that starts
# with it, and its own "model" key — not one inside a nested object: a tool
# result can show such JSON, seen live). One writer at a time: the chat daemon
# adds aliases too (model_alias.add_alias, same lock file) — without the lock
# a heal racing this render wrote the old models.yml back. flock is in the
# image (util-linux); without it (a dev Mac) the render runs unlocked.
_ALIAS_ID_RE='[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}'
_JSON_VALUE='("[^"]*"|[^,{}"]*|\{[^{}]*\})'
exec 9>>"${MODELS_DIR}/.models.lock"
if command -v flock >/dev/null 2>&1; then
    flock 9 || true
fi
_ALIAS_IDS=$(
    {
        if [ -d "${MODELS_DIR}/sessions" ]; then
            grep -rahE --include='*.jsonl' --exclude-dir=.mc '^\{"type": ?"model_change"' \
                "${MODELS_DIR}/sessions" 2>/dev/null \
                | sed -nE "s/^\\{\"type\": ?\"model_change\"(, ?\"[^\"]*\": ?${_JSON_VALUE})*, ?\"model\": ?\"mc-openai\\/(${_ALIAS_ID_RE})\"[,}].*/\\3/p"
        fi
        if [ -f "${MODELS_DIR}/model-aliases" ]; then
            tr -d '\r' < "${MODELS_DIR}/model-aliases" | grep -xE "$_ALIAS_ID_RE" 2>/dev/null
        fi
    } | LC_ALL=C sort -u | grep -vxF -e "$_MODEL" | head -n 100
)
_ALIAS_YAML=""
for _alias in $_ALIAS_IDS; do
    _ALIAS_YAML="${_ALIAS_YAML}
      - id: \"${_alias}\"
        name: \"${_alias}\"
        reasoning: true
        contextWindow: ${OMP_CONTEXT_WINDOW:-262144}
        maxTokens: ${OMP_MAX_TOKENS:-32768}
        input: ${_MODEL_INPUT_YAML}${_IMAGE_BUDGET_YAML}${_COMPAT_YAML}"
done
# The list first: the chat daemon hides what it names, so an alias in
# models.yml is never offered before the list names it.
{ [ -z "$_ALIAS_IDS" ] || printf '%s\n' "$_ALIAS_IDS"; } \
    | _atomic_write "${MODELS_DIR}/model-aliases" 600

# 600: the file carries the API key (apiKey).
_atomic_write "${MODELS_DIR}/models.yml" 600 <<YAML
providers:
  mc-openai:
    name: MC OpenAI-compatible endpoint
    baseUrl: ${_BASE_URL}
    api: openai-completions
${_AUTH_LINE}
    models:
      - id: ${_MODEL}
        name: ${_MODEL}
        # Without this flag omp renders vLLM's separated reasoning deltas
        # as ordinary text instead of a collapsible thinking block. For models
        # without reasoning it does no harm (the field then never arrives).
        reasoning: true
        contextWindow: ${OMP_CONTEXT_WINDOW:-262144}
        maxTokens: ${OMP_MAX_TOKENS:-32768}
        # Vision capability (W3, 2026-09-06): see the comment above at
        # OMP_MODEL_INPUT. [text] is the safe default.
        input: ${_MODEL_INPUT_YAML}${_IMAGE_BUDGET_YAML}${_COMPAT_YAML}${_ALIAS_YAML}
YAML
# Both files are written: the daemon may add aliases again.
exec 9>&-

# ── omp.env ──────────────────────────────────────────────────────────────────
# Re-read by launch-omp.sh on EVERY respawn — this is the lever that makes
# the container restart unnecessary.
mkdir -p "$(dirname "$OMP_ENV_FILE")"
_atomic_write "$OMP_ENV_FILE" 600 <<ENVFILE
OPENAI_BASE_URL=${_BASE_URL}
OPENAI_MODEL=${_MODEL}
OPENAI_API_KEY=${OPENAI_API_KEY:-sk-noauth}
OMP_MODEL_SELECTOR=${OMP_MODEL_SELECTOR}
OMP_PROFILE=${OMP_PROFILE}
OMP_HOME=${OMP_HOME}
PI_CODING_AGENT_DIR=${PI_CODING_AGENT_DIR:-${OMP_HOME}/agent}
OMP_HOOK_FILE=${OMP_HOOK_FILE:-/opt/omp-bridge/turn-end-hook.mjs}
OMP_TURN_SIGNAL_FILE=${OMP_TURN_SIGNAL_FILE:-${OMP_HOME}/turn-signal.ndjson}
OMP_DEFAULT_CWD=${OMP_DEFAULT_CWD:-/workspace}
HOME=${HOME}
PATH=${PATH}
ENVFILE

# ── Update the running tmux session ──────────────────────────────────────────
# Belt and braces: `launch-omp.sh` does read omp.env, but the tmux server
# environment is the second way a respawn gets its values. If it still holds
# the old model, the outcome would depend on which way wins first. If tmux is
# missing (call from outside the container), that is not an error.
if command -v tmux >/dev/null 2>&1; then
    _session="${AGENT_NAME:-omp-agent}"
    if tmux has-session -t "$_session" 2>/dev/null; then
        for _kv in \
            "OPENAI_BASE_URL=${_BASE_URL}" "OPENAI_MODEL=${_MODEL}" \
            "OPENAI_API_KEY=${OPENAI_API_KEY:-sk-noauth}" \
            "OMP_MODEL_SELECTOR=${OMP_MODEL_SELECTOR}"; do
            tmux set-environment -g "${_kv%%=*}" "${_kv#*=}" 2>/dev/null || true
        done
    fi
fi

# ── omp configuration (config.yml via `omp config set`) ──────────────────────
# A hand-written config.yml is NOT respected by omp — confirmed
# in-container (omp v16.2.13, see entrypoint.sh) —, `omp config set` is the
# only way that reaches the profile store.
#
# ── Model roles + built-in providers (fix 20.10.2026, ADR-086) ─────────────
# omp's subagents pick their model by ROLE: `task` → @task, `scout` → @smol,
# `reviewer` → @slow (`omp agents unpack`, omp 18.10.1); the effort judge uses
# `judge`, a fresh ACP session `default`. omp resolves an empty role across
# every AVAILABLE model, and OPENAI_API_KEY in omp's environment (`sk-noauth`,
# or the real key of a keyed cloud runtime) makes omp's built-in `openai`
# provider available. Live 20.10.2026: subagents went to api.openai.com ("401
# invalid_api_key (sk-noauth)"); on a keyed runtime MC's key would go to a
# third party. Three writes, each on its own with its own WARN, the lock first
# (one failing write, e.g. a setting renamed by an omp bump, must not skip the
# others):
#   * disabledProviders: omp's built-in model providers (list below). omp has
#     no allowlist (`enabledProviders` only governs skill/rule sources); it
#     checks disabledProviders for availability, roles and fallback chains.
#     Kept enabled: `web` (web_search backends, no model route), `local`
#     (in-container tiny models), `cursor` (the same id is omp's .cursor
#     rules source, the setting is shared; the model provider needs a cursor
#     login MC never has). Source: the provider catalog of the omp 18.14.2
#     binary plus `llama.cpp`, a keyless discovery provider outside it (omp
#     probes 127.0.0.1:8080, LLAMA_CPP_BASE_URL — since 18.13 also :9931 —
#     and lists what answers).
#     ONE keyless discovery provider stays enabled on purpose: `lm-studio`
#     (loopback :1234/v1/models, no key). omp refreshes its model registry —
#     re-reads models.yml — for a model it does not know only while some
#     discovery provider is enabled (`getDiscoverableProviders().length > 0`
#     in omp 18.10.1). A running omp (the chat daemon lives for days) needs
#     that refresh to find the new model after a reload/runtime switch; with
#     all three locked its subagents fail (container test c3). lm-studio, not
#     llama.cpp: 8080 is the common dev-server port, and llama.cpp re-probes
#     on every refresh; lm-studio caches its probe for 24 h.
#   * modelRoles: every chat role + judge → the bound model; vision only on a
#     vision runtime (else images.blockImages, below). `widget` (omp
#     18.12.3+) designs background job widgets and resolves like `smol` when
#     unset; it is pinned like every other chat role. A record setting is
#     written whole: omp 18.10.1 answers `modelRoles.vision` with "Unknown
#     setting" (the old vision branch never set the role). Writing it whole
#     also drops a stale vision role after a switch.
#   * task.agentModelOverrides: empty (it outranks the roles per agent).
# LIMIT: all of this is omp's PROFILE layer. omp merges project settings from
# the working directory over it, and a project `disabledProviders` list
# REPLACES this one: `<cwd>/.omp/config.yml` or `<cwd>/.claude/settings.json`
# with `disabledProviders: []` re-enables `openai`, and OPENAI_API_KEY in omp's
# environment goes to api.openai.com again (live, omp 18.10.1). omp has no
# switch that turns project settings off. The structural fix is to keep
# OPENAI_API_KEY out of every omp child environment (models.yml already
# carries the key for mc-openai) — outside this script, still open.
# omp bump: both lists come from the omp 18.14.2 binary. _OMP_LOCK_CHECKED
# names that version: a CI test ties it to the pin in docker/cli-versions.json,
# and a different installed omp (the in-product CLI update skips CI) gets a
# WARN below. Re-check with tests/test_render_omp_model_roles.py and
# MC_OMP_IMAGE=<image>: part c shows every new, still open provider or role.
_OMP_LOCK_CHECKED=18.14.2
_MODEL_ROLES="default smol slow plan commit tiny memory task advisor widget judge"
if [ "$_SUPPORTS_VISION" = "1" ]; then
    _MODEL_ROLES="${_MODEL_ROLES} vision"
fi
_OMP_BUILTIN_PROVIDERS="abliteration aiand aimlapi alibaba-coding-plan
alibaba-token-plan amazon-bedrock anthropic apple azure azure-openai-responses
baseten bedrock-mantle cerebras charm-hyper cline-pass cloudflare-ai-gateway
cloudflare-workers-ai commandcode coralbricks coreweave deepinfra deepseek devin
factory-droid firepass fireworks github-copilot gitlab-duo gitlab-duo-agent
gmi-cloud google google-antigravity google-gemini-cli google-vertex groq helmcode
huggingface inception kilo kimi-code litellm llama.cpp meta minimax minimax-code
minimax-code-cn mistral moonshot muse-code nanogpt novita nvidia ollama
ollama-cloud openai openai-codex opencode-go opencode-zen openrouter qianfan
sakana sambanova siliconflow siliconflow-cn singularityapi-dev
singularityapi-tech snowflake stepfun synthetic together typesafe umans venice
vercel-ai-gateway vllm wafer-serverless xai xai-oauth xiaomi
xiaomi-token-plan-ams xiaomi-token-plan-cn xiaomi-token-plan-sgp yolo-auto zai
zenmux zhipu-coding-plan"
# A provider ID that looks like a model name: it BLOCKS a provider, it does
# not choose a model — hence the allow marker for
# backend/tests/test_no_hardcoded_models.py on exactly this line.
_OMP_BUILTIN_PROVIDERS="${_OMP_BUILTIN_PROVIDERS} qwen-portal"  # model-catalog: allow

if command -v omp >/dev/null 2>&1; then
    # WARN lines go to stdout like every other line here: the entrypoint's
    # first call drops stderr (`2>/dev/null`), stdout lands in the container log.
    _omp_version="$(omp --version 2>/dev/null | head -n 1)"
    _omp_version="${_omp_version##*/}"
    if [ "$_omp_version" != "$_OMP_LOCK_CHECKED" ]; then
        echo "[render-omp-config] WARN: omp ${_omp_version:-unknown} — provider lock and model roles were checked for omp ${_OMP_LOCK_CHECKED}; new providers/roles stay open (tests/test_render_omp_model_roles.py mit MC_OMP_IMAGE)"
    fi

    # JSON via python3, not by hand: model ids may contain `/`, `:` etc. If
    # that fails the value stays empty and the write's own WARN fires.
    _DISABLED_JSON=$(python3 -c 'import json, sys
print(json.dumps(sys.argv[1].split()))' "$_OMP_BUILTIN_PROVIDERS" 2>/dev/null) || _DISABLED_JSON=""
    _ROLES_JSON=$(python3 -c 'import json, sys
print(json.dumps({r: sys.argv[1] for r in sys.argv[2].split()}))' \
        "$OMP_MODEL_SELECTOR" "$_MODEL_ROLES" 2>/dev/null) || _ROLES_JSON=""

    if [ -n "$_DISABLED_JSON" ] \
        && omp config set disabledProviders "$_DISABLED_JSON" >/dev/null 2>&1; then
        echo "[render-omp-config] built-in model providers blocked (disabledProviders, profile level)"
    else
        echo "[render-omp-config] WARN: omp config set disabledProviders failed — built-in providers (openai etc.) stay reachable for subagents"
    fi
    if [ -n "$_ROLES_JSON" ] \
        && omp config set modelRoles "$_ROLES_JSON" >/dev/null 2>&1; then
        echo "[render-omp-config] model roles (${_MODEL_ROLES}) → ${OMP_MODEL_SELECTOR}"
    else
        echo "[render-omp-config] WARN: omp config set modelRoles failed — subagents could end up on a built-in provider instead of ${OMP_MODEL_SELECTOR}"
    fi
    if omp config set task.agentModelOverrides '{}' >/dev/null 2>&1; then
        :
    else
        echo "[render-omp-config] WARN: omp config set task.agentModelOverrides failed — an old per-subagent entry beats the model roles"
    fi

    # ── Compaction: text summary first (2026-11-19) ─────────────────────────
    # omp 18.14.2 default order: remote, snapcompact, handoff, shake, soft.
    # remote needs server compaction (remoteEndpoint or an openai-responses /
    # anthropic route) — mc-openai speaks openai-completions, so omp skips it;
    # snapcompact ("history onto dense bitmap images the active vision model
    # reads back", no LLM call) is then the FIRST method on every vision
    # runtime. Measured on a local vision omp agent, 13.11.2026 (long coding
    # run, 393K window): snapcompact frames (196×71 chars, ~1100 tokens
    # each) plus "older middle history dropped" — 3/7 facts readable, the run
    # report gave a wrong start time; omp's `soft` text summary kept 12/12 of
    # the same probe questions in 17K tokens. A later run with soft first: every
    # fact survived 10 compactions. Soft first holds for every MC agent: the
    # cause is the method, not the model. A text runtime never reaches
    # snapcompact anyway; for it the change is soft before handoff.
    # The order is only re-read when omp starts (a long-lived `omp acp` keeps
    # its value): the entrypoint renders before omp starts, a reload reaches
    # the next omp process.
    # A hand edit of config.yml does not survive a recreate (this script
    # rewrites the profile on every start) — set OMP_COMPACTION_METHOD_ORDER
    # on the container instead: a comma list of soft, shake, handoff,
    # snapcompact, remote, or `omp-default` for omp's own order. omp itself
    # takes ANY array (`omp config set … '["bogus"]'` exits 0) and drops
    # unknown names when it reads it — an empty result means no compaction at
    # all — so unknown names are dropped here, loudly, and an order left empty
    # falls back to the default.
    _COMPACTION_DEFAULT="soft,shake,handoff,snapcompact"
    _compaction_order="${OMP_COMPACTION_METHOD_ORDER:-$_COMPACTION_DEFAULT}"
    if [ "$_compaction_order" = "omp-default" ]; then
        omp config reset compaction.methodOrder >/dev/null 2>&1 \
            && echo "[render-omp-config] Verdichtung: omps eigene Reihenfolge (OMP_COMPACTION_METHOD_ORDER=omp-default)" \
            || echo "[render-omp-config] WARN: omp config reset compaction.methodOrder failed"
    else
        # One python call: WARN lines first, the JSON order as the last line.
        _compaction_out=$(python3 -c 'import json, sys
known = ("soft", "shake", "handoff", "snapcompact", "remote")
order = []
for name in sys.argv[1].replace(",", " ").split():
    if name not in known:
        print("[render-omp-config] WARN: OMP_COMPACTION_METHOD_ORDER: unknown method " + repr(name) + " discarded")
    elif name not in order:
        order.append(name)
if not order:
    print("[render-omp-config] WARN: OMP_COMPACTION_METHOD_ORDER without a valid method — default " + sys.argv[2])
    order = sys.argv[2].split(",")
print(json.dumps(order))' "$_compaction_order" "$_COMPACTION_DEFAULT" 2>/dev/null) || _compaction_out=""
        _COMPACTION_JSON=$(printf '%s\n' "$_compaction_out" | tail -n 1)
        printf '%s\n' "$_compaction_out" | sed '$d'
        if [ -n "$_COMPACTION_JSON" ] \
            && omp config set compaction.methodOrder "$_COMPACTION_JSON" >/dev/null 2>&1; then
            echo "[render-omp-config] Verdichtung: compaction.methodOrder ${_COMPACTION_JSON}"
        else
            echo "[render-omp-config] WARN: omp config set compaction.methodOrder failed — omp compacts in its own order (images before text)"
        fi
    fi

    # Non-vision case: instead of just leaving `modelRoles.vision` unset
    # (omp's own resolution path then searches across ALL registered
    # models for an image-capable one and would still hit the built-in
    # default provider — see the comment above), `images.blockImages: true`
    # is set. In the omp binary this is the FIRST check before any model
    # resolution for image questions
    # (`if (settings.get("images.blockImages")) throw …`) — omp then rejects the
    # image with its own, clear error message instead of sending the
    # `sk-noauth` key to api.openai.com.
    # The vision role itself is part of the modelRoles write above (its own
    # line says whether it landed), so this line claims only what it set.
    if [ "$_SUPPORTS_VISION" = "1" ]; then
        omp config set images.blockImages false >/dev/null 2>&1 \
            && omp config set images.questionTimeoutMs 120000 >/dev/null 2>&1 \
            && echo "[render-omp-config] vision active: images.blockImages=false, images.questionTimeoutMs=120000" \
            || echo "[render-omp-config] WARN: omp config set (vision) failed"
    else
        omp config set images.blockImages true >/dev/null 2>&1 \
            && echo "[render-omp-config] no vision model: images.blockImages=true (omp rejects images instead of asking an external model)" \
            || echo "[render-omp-config] WARN: omp config set (images.blockImages) failed"
    fi

    # ── Browser: the shared agent browser (cdp-browser) ─────────────────────
    # omp's own Chrome launch always fails on arm64. Instead omp attaches
    # through the local relay (cdp-relay.sh, 127.0.0.1) to the shared
    # Chromium — with WebGL, and visible in the browser panel.
    # This is only set if the service name resolves: without a running
    # cdp-browser (browser profile off, foreign install) omp keeps its
    # own behaviour instead of running against a dead relay. A reload
    # (`docker exec … render-omp-config.sh`) re-applies both.
    _cdp_target="${OMP_BROWSER_CDP_TARGET-cdp-browser:9300}"
    _cdp_port="${OMP_BROWSER_CDP_PORT:-9222}"
    _cdp_host="${_cdp_target%:*}"
    case "$_cdp_target" in
        ""|off|none|0) _cdp_on=0 ;;
        *)
            if python3 -c 'import socket, sys; socket.gethostbyname(sys.argv[1])' \
                    "$_cdp_host" >/dev/null 2>&1; then
                _cdp_on=1
            else
                _cdp_on=0
            fi
            ;;
    esac
    if [ "$_cdp_on" = "1" ]; then
        # Agent assignment (2026-10-04): if the target is a cdp-gateway,
        # the cdpUrl carries the path `/a/<slug>` — the same decision
        # cdp-relay.sh makes (both ask cdp_relay.py --agent-path, one
        # source). That alone is NOT enough: Puppeteer drops the path for
        # /json/version; so the relay sets it on every request
        # itself. Here it makes the assignment visible (`omp config get
        # browser.cdpUrl`) and also applies to omp's own reachability probe.
        _self="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
        _relay_py="$(cd "$(dirname "$_self")" && pwd)/cdp_relay.py"
        _cdp_agent_path=""
        if [ -f "$_relay_py" ]; then
            _cdp_agent_path="$(OMP_BROWSER_CDP_TARGET="$_cdp_target" python3 "$_relay_py" --agent-path 2>/dev/null || true)"
        fi
        _cdp_url="http://127.0.0.1:${_cdp_port}${_cdp_agent_path}"
        omp config set browser.cdpUrl "$_cdp_url" >/dev/null 2>&1 \
            && echo "[render-omp-config] Browser: shared agent browser (${_cdp_target} via ${_cdp_url})" \
            || echo "[render-omp-config] WARN: omp config set browser.cdpUrl failed"
    else
        omp config reset browser.cdpUrl >/dev/null 2>&1 || true
        echo "[render-omp-config] Browser: no shared agent browser reachable (${_cdp_target:-off}) — omp uses its own behaviour"
    fi
fi

_ALIAS_COUNT=$(printf '%s' "$_ALIAS_IDS" | grep -c . || true)
echo "[render-omp-config] models.yml + omp.env written (${_BASE_URL}, model ${_MODEL}, ${_ALIAS_COUNT} former model id(s) as aliases)"
