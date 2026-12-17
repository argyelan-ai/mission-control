# Sealed place — operator runbook

A sealed place (ADR-110, ADR-114) is an omp harness in a container with no
network: one socket to the egress guard, read-only MC tools, the operator's
local model behind the guard, its MC token held by the guard only. This page
creates, starts, checks, stops and removes one.

Placeholders: `<slug>` is the place's slug, `<SLUG>` the same in upper case
with `-` → `_`, `<id>` its agent id, `<board-id>` a board, `<runtime>` the
runtime slug or id of the model server, `<op-token>` an operator token,
`<mc>` the MC base URL. Run the shell commands from the MC checkout the stack
runs from (the deploy worktree), with the compose project `mission-control`.

## What it needs

| Need | Why | Check |
|---|---|---|
| backend at or after ADR-110 PR 5, deployed | routes, the guard image (it runs from the backend image), the profile with the write-route body rules, the health cycle | `docker compose -p mission-control exec -T -u mcuser backend python -c "from app.egress_proxy.profile import load_profile; print(load_profile('sealed.reader').hash)"` equals the hash the image's seal check prints |
| a runtime row for the model server | the guard's model upstream | `endpoint` is `http://<lan-or-tailnet-ip>:<port>` or that plus `/v1` — no hostname other than `*.ts.net`, no https, no other path; `model_identifier` is the served model id |
| the omp fleet image `mc-omp-agent:latest` | the sealed image builds on it | `docker image inspect mc-omp-agent:latest` |
| the guard's bindings folder is the one the backend writes to | MC writes `docker/egress/bindings.json` under `MC_REPO_PATH` (inside the backend that is `<checkout the stack runs from>/docker`). The guard bind-mounts `./docker/egress` of the compose project — right only when `MC_REPO_PATH` *is* that checkout's host path. When the stack runs from another checkout (a deploy worktree), set `MC_REPO_HOST_PATH` (`.env` of that checkout, or the backend `environment:` of a compose override) to its absolute host path: the guard then mounts `<MC_REPO_HOST_PATH>/docker/egress`, the same absolute string for the backend's compose calls and for `scripts/start-all.sh` / `scripts/egress-guard-sync.sh`. A wrong folder → the guard refuses the file (`MC_EGRESS_BINDINGS_SHA256`) and `start` stops the place (`guard_bindings`) | `docker compose -p mission-control exec -T -u mcuser backend printenv MC_REPO_HOST_PATH` prints the checkout's path (`pwd` in it) or nothing when `MC_REPO_PATH` already is it; `grep /etc/mc-egress docker/docker-compose.agents.yml` names that folder; `docker inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/mc-egress"}}{{.Source}}{{end}}{{end}}' mc-egress-guard` equals `$(pwd)/docker/egress`; `docker exec mc-egress-guard sha256sum /etc/mc-egress/bindings.json` equals `sha256sum docker/egress/bindings.json`; `docker compose -p mission-control exec -T -u mcuser backend python -m app.services.sealed_places guard` prints `"ok": true` once a place runs |

The model server may answer streams without a length (close-delimited SSE):
the guard accepts that for the `model` upstream (ADR-114).

## 1. Build the image

```bash
scripts/build-agent-images.sh omp          # only if mc-omp-agent is missing or old
scripts/build-agent-images.sh sealed-omp   # → mc-sealed-omp:latest
```

The build refuses an omp binary whose version differs from
`docker/mc-sealed/omp/pins.json`. `MC_SEALED_OMP_IMAGE` (backend environment)
names another tag if needed.

The place check runs a live gate probe at every start (the real omp against
a loopback stand-in model asking for omp's built-in `bash`; the gate must
block it). The same probe with two sabotage hooks, against an image, without
network:

```bash
python3 scripts/tests/sealed_egress/gate_probe_real_omp.py --image mc-sealed-omp:latest
```

Three lines, all `"ok": true` (gate blocks; an allow-all hook and a hook that
never registers are both caught).

## 2. Create the row

No name of the place is written into the repository. Create it through the
API (operator role); `sealed` is set here and never later:

```bash
curl -sS -X POST <mc>/api/v1/agents -H "Authorization: Bearer <op-token>" \
  -H 'Content-Type: application/json' -d '{
    "name": "<name>", "board_id": "<board-id>",
    "agent_runtime": "cli-bridge", "harness": "omp", "runtime_id": "<runtime>",
    "scopes": ["tasks:read", "project:read", "chat:session", "heartbeat"],
    "sealed": true}'
```

The token in the answer is not used: provisioning replaces it.

## 3. Provision

```bash
curl -sS -X POST <mc>/api/v1/agents/<id>/provision -H "Authorization: Bearer <op-token>"
```

or `docker compose -p mission-control exec -T -u mcuser backend python -m app.services.sealed_places provision <slug>`.

What it does, in order (`backend/app/services/sealed_places.py`):

1. refuses (422, fixed sentences) a row that cannot be sealed: no tool
   allow-list in the harness (`tool_allowlist`), not a container place,
   archived, no runtime, a model target off the LAN/tailnet (or on a Docker
   network, with a user part, or another path than `/v1`), a slug whose
   `MC_TOKEN_<SUFFIX>` another agent already has (`a-b` and `a_b`);
2. refuses while the place's container runs, or while docker cannot say
   whether it does — stop it first;
3. renders without writing (a render that fails rotates nothing);
4. rotates the place's token; stores it in the vault under provider
   `mc-sealed` (never `mc-agent`, which `/internal/bootstrap` serves) and as
   one line `MC_TOKEN_<SLUG>=…` in `docker/.env.agents` (a symlink is kept,
   the file is locked while it is written);
5. writes `docker/docker-compose.agents.yml` with every provisioned sealed
   place: service `mc-sealed-<slug>`, service `egress-guard` (it carries the
   bindings file's sha256), volumes, and `docker/egress/bindings.json` (no
   secret). If this write fails, step 4 is taken back: the env line, the
   vault secret and the token hash are the old ones again.

Nothing is started. `GET /api/v1/agents/<id>` shows `provision_status:
provisioned`.

## 3a. Thinking (per place)

A sealed place thinks **off** by default: every model request carries
`chat_template_kwargs.enable_thinking=false`, the per-request switch vLLM and
SGLang chat templates read (a template without that switch ignores it). Why:
the acceptance trial S2 (ADR-110 §10) measured a median of 29 s per answer
with unbounded thinking — 1000–2800 output tokens per question at about 45
tokens/s — against a 6 s target. The seven read sentences need tool calls,
not long reasoning.

The setting lives on the place's row (`dispatch_config.sealed_thinking`):

| Value | Effect |
|---|---|
| `off` (default) | `OMP_THINKING_OFF=1` → `enable_thinking: false` in models.yml; the runtime's thinking cap is dropped |
| `runtime` | like the fleet: the bound runtime's thinking cap (`thinking_budget`), often none |
| a number, 1 to 1048576 | that many thinking tokens (`thinking_budget`) — for engines that honour it |

```bash
docker compose -p mission-control exec -T -u mcuser backend python -m app.services.sealed_places thinking <slug>          # show
docker compose -p mission-control exec -T -u mcuser backend python -m app.services.sealed_places thinking <slug> runtime  # set
```

It takes effect with the next provision (stop, provision, start: the
environment is rendered there). An unusable value is a provision problem
(422), never a silent default. The guard's body rule already allows exactly
`chat_template_kwargs: {"enable_thinking": <bool>}` (vector
`model_chat_thinking_off`).

## 3b. System prompt and tool offering

A sealed place does not run omp's coder prompt. Its own prompt is
`docker/mc-sealed/omp/system-prompt.md` (English; it tells the model to
answer in the language of the question, to read MC through its tools only,
to be brief, to give numbers with their source, to say plainly when data is
missing and never to invent any). The image ships it read-only at
`/opt/mc-seal/omp/system-prompt.md`; `pins.json` pins its sha256 and the
place check refuses a drifted, missing or unpinned file (`system_prompt`,
exit 17). Why: trial S2r (ADR-110 §10) saw the model try read/bash/glob in 9
of 20 probes — one wasted model round of about 3 s each — and English
lead-in lines in German chats.

The chat daemon starts omp as

```
omp acp --hook /opt/mc-seal/omp/seal-gate.mjs --no-tools --no-context-files \
  --no-skills --no-rules --append-system-prompt= --system-prompt=/opt/mc-seal/omp/system-prompt.md
```

`--no-tools` takes omp's built-in tools out of what the model is offered:
it sees exactly the eight MC tools. The gate stays the lock (it still blocks
every name outside the catalog; the live gate probe still proves it with a
built-in tool); `--no-tools` only stops the model from wasting rounds on
tools it may not use. The other flags keep anything omp would discover on
disk (AGENTS.md, skills, rules, APPEND_SYSTEM.md) out of the prompt. omp
appends one fixed block of its own (workstation facts and three closing
rules); the ACP probe accepts exactly that block and nothing else, and it
plants a canary `AGENTS.md` and `.omp/APPEND_SYSTEM.md` in its session
folder that must never reach the model (`context_injected`).

Changing the prompt: edit the file, put its new sha256 into `pins.json`
(`system_prompt.sha256`; `backend/tests/test_sealed_system_prompt.py` holds
the two equal), rebuild the image, stop and start the place.

## 4. Start

```bash
curl -sS -X POST <mc>/api/v1/agents/<id>/start -H "Authorization: Bearer <op-token>"
```

In order: `docker compose config` through the ADR-114 checks (a violation
or a missing service: nothing starts, 502 `compose_config`); compose up of
`egress-guard` and `mc-sealed-<slug>` (compose recreates the guard whenever
a binding changed — its service carries the bindings hash); the guard must
read the very bindings file MC wrote (`guard_bindings`, else the place is
stopped); the outside check (`docker inspect`; a violation stops it). An
archived row is refused (422).

From then on the backend's health cycle (every 60 s) covers every sealed row
and every `mc-sealed-*` container, whatever the row's status: the outside
check on a running place, the exit code of a stopped one, a stop for a
sealed container without a provisioned row, a `left_out` report for a
provisioned row the render had to leave out (also logged as an error), and a
recreate of a guard whose bindings hash is not the file's.
`MC_SEALED_WATCH=0` turns the cycle off — the backend logs a warning.

`scripts/start-all.sh` regenerates `docker/.env.agents` from both vault
providers and starts the place with the fleet.

## 5. Verify

Each check has one expected result.

| What | Command | Expected |
|---|---|---|
| seal check passed | `docker logs mc-sealed-<slug> 2>&1 \| grep -m1 '"seal_check"'` and `docker inspect -f '{{.State.Status}}' mc-sealed-<slug>` | `{"seal_check": "ok", "code": 0, …}`, `running` |
| outside check | `docker compose -p mission-control exec -T -u mcuser backend python -m app.services.sealed_places watch <slug>` | the place with `"state": "running"` |
| MC sees it sealed | `docker exec mc-sealed-<slug> python3 -c "import json,urllib.request as u; r=u.Request('http://127.0.0.1:18080/mc/api/v1/agent/me', headers={'Authorization':'Bearer mc-sealed-placeholder'}); print(json.load(u.urlopen(r))['sealed'])"` | `True` |
| eight catalog tools (the server) | `docker exec mc-sealed-<slug> python3 -c "import asyncio,json; from fastmcp import Client; from fastmcp.client.transports import StdioTransport; e=json.load(open('/home/agent/.omp/profiles/mc-agent/agent/mcp.json'))['mcpServers']['mc']; c=Client(StdioTransport(command=e['command'],args=e['args'],env=e['env'])); exec('async def m():\n async with c:\n  print(sorted(t.name for t in await c.list_tools()))'); asyncio.run(m())"` (the server must get the environment from the place's `mcp.json`; started without it, mc-mcp runs in operator mode and lists every tool) | the eight names of the tool catalog: `ext_status`, `mc_agents`, `mc_box_status`, `mc_checklist`, `mc_get_deliverables`, `mc_get_project`, `mc_projects`, `mc_tasks` |
| catalog tools (the chat) | `docker exec mc-sealed-<slug> python3 /opt/mc-seal/omp/acp_probe.py` — the place check's last step again: `omp acp` opened as the chat daemon opens it (new session, then a loaded one), a loopback stand-in model records what it is offered; no MC call, no model call | `{"acp_probe": "ok", "detail": "tools_offered"}` — the probe compares what omp offers with the catalog names in `gate-names.json` (no built-in tool may be offered) and the system message with the place's prompt (§3b) |
| thinking | `docker exec mc-sealed-<slug> grep -A4 'compat:' /home/agent/.omp/profiles/mc-agent/agent/models.yml` | with the default `off`: `chat_template_kwargs:` / `enable_thinking: false` (see §3a) |
| a model answer through the guard | `docker exec -w /work mc-sealed-<slug> timeout 180 omp -p --hook /opt/mc-seal/omp/seal-gate.mjs --model "mc-openai/$(docker exec mc-sealed-<slug> printenv OPENAI_MODEL)" --cwd /work --no-session "Reply with exactly the word READY."` | `READY`; the guard's audit (`docker exec mc-egress-guard tail -n 3 /var/log/mc-egress/audit.jsonl`) shows `POST /v1/chat/completions` allowed for `<slug>` |
| no token on the sealed side | see below | `0` three times |

The token check greps on the host and reads the token from the env file
through a file descriptor — it is never on a command line (no process list,
no shell history):

```bash
T='^MC_TOKEN_<SLUG>='
docker inspect mc-sealed-<slug> | grep -cFf <(sed -n "s/$T//p" docker/.env.agents)
docker exec mc-sealed-<slug> env | grep -cFf <(sed -n "s/$T//p" docker/.env.agents)
docker exec mc-sealed-<slug> tar -cf - --exclude=./proc --exclude=./sys -C / . 2>/dev/null \
  | grep -acFf <(sed -n "s/$T//p" docker/.env.agents)
```

A seal check that fails stops the container with its code; the health cycle
stops the restart loop and writes one error card into the place's main chat
(`seal_failed`, EN/DE sentence per code):

| Exit | Case | Usual cause |
|---|---|---|
| 10 | interfaces | the container has a network |
| 11 / 12 | sockets / socket_files | something listens or a socket file is reachable |
| 13 | mounts | a mount differs from the manifest |
| 14 | canaries | a secret file or credential variable is reachable |
| 15 | matrix | a guard decision differs from the vectors, or `/agent/me` is not `sealed` |
| 16 | guard_health | guard down, or it runs another profile hash (backend and image from different commits) |
| 17 | harness | `place_check.py`: omp version, model settings, pins, provider lock, gate self-test, live gate probe (`gate_probe`) ACP session probe (`acp_probe`: the chat would not offer the model exactly the catalog's MC tools and nothing else, or would not run the place's prompt) or the system prompt pin (`system_prompt`) |
| 18 | connect | the egress socket is missing |
| 19 | config | seal configuration missing in the image |
| 20 | forwarder | the loopback forwarder did not run |
| — | outside | the outside check found the running container not sealed |

## 6. Stop

```bash
curl -sS -X POST <mc>/api/v1/agents/<id>/stop -H "Authorization: Bearer <op-token>"
```

(`docker stop mc-sealed-<slug>` does the same.) The guard keeps running for
other places.

## 7. Remove (the way back)

```bash
docker compose -p mission-control exec -T -u mcuser backend python -m app.services.sealed_places remove <slug>
```

Stops the container (allowed even in an update drain), removes it and asks
the daemon to confirm it is gone. If it is not gone — docker busy,
unreachable, or in an update drain — nothing else is changed and the command
prints `"ok": false` with the reason: run it again later. Once it is gone:
renders the fleet file without the place (the guard service and the bindings
file go with the last place; otherwise the guard is recreated without its
binding), deletes the token line and the `mc-sealed` vault secret, removes
the volumes `mc-egress-<slug>` and `mc-sealed-<slug>-omp`, clears the token
hash and sets the row back to `local`. Each of these steps is reported;
`"ok"` is `true` only when all held (a guard recreate that was deferred is
repeated by the health cycle). It is idempotent.

Archiving a sealed place runs the same steps (and is refused, 409, while
the container cannot be removed); restoring it only clears the flag —
provision and start bring it back. Deleting an archived place runs remove
again, whatever its status says. `POST /agents/<id>/reset-token` is refused
(409) for a sealed place: provision it again instead.

Check: `docker ps -a --filter name=mc-sealed-<slug>` and `docker ps -a
--filter name=mc-egress-guard` are empty (the latter only when it was the last
place), `grep -c '^MC_TOKEN_<SLUG>=' docker/.env.agents` is `0`,
`grep -c 'mc-sealed-<slug>' docker/docker-compose.agents.yml` is `0`.

A sealed place never switches its runtime: remove it, set the runtime on the
row, provision and start it again.

## 8. Chat in MC (7a)

The place's chat works like any agent chat: the place is in the chat list
(row `sealed: true`, matched against `mc-sealed-<slug>`), with its main chat,
"+ New chat" and `/new`. Messages go through the same transport as every
ACP agent (`docker exec … acp_chat_ctl.py`, now into `mc-sealed-<slug>`;
held jobs re-sent after a busy turn go there too). Nothing is added to the
guard and the place keeps `network_mode: none`.

**How the answers reach MC.** MC's chat readers read omp sessions from a
host folder, and the place has only its named volume (no bind mount, ADR-114).
So the backend copies the place's session tree
(`/home/agent/.omp/profiles/mc-agent/agent/sessions`) into
`~/.mc/sealed-chats/<slug>/omp-sessions`, through the same `docker exec`
channel (`docker exec -i -u agent mc-sealed-<slug> python3 -I -S -c …`, a
stdlib reader that only lists and reads; it opens no socket). Rounds are
incremental: MC sends size, mtime and a tail hash per file it has, the place
answers with appended bytes or a whole file. MC checks every answer again:
names `[A-Za-z0-9_@+=,.-]`, no `..`, no absolute path, only `.jsonl` / `.json`,
at most 6 folders deep, no links followed on either side, 64 MiB per file and
16 MiB per round; a file the place no longer has is removed from the copy.
The copy runs every second while a chat of the place is open or was written
to in the last 3 minutes, else every 30 seconds, and once before the history
of a sealed chat is read. Lock 5 (display neutralisation) applies on read as
before. `MC_SEALED_WATCH=0` turns it off together with the seal watch.

**Options sheet.** The ⋯ sheet of a sealed chat (and the lock button in the
desktop header) opens the seal panel (`GET /agents/<id>/seal`): what the
place may read, in words (its tool catalog, mapped in
`sealed_places.CAPABILITY_OF_TOOL`), that it may keep its own chats, its one
model and thinking setting, and whether it runs sealed now (a failed seal
check shows its case). It offers no model, harness or thinking switch: the
backend refuses them too (`409 sealed_place` for a chat switch, no effort or
model offer, `set_effort` / `set_model` refused).

**Unseal (admin only).** `POST /agents/<id>/unseal` with `{"confirm": true}`
runs step 7 (remove) and, only once the container is gone, clears the
`sealed` flag: the row becomes an ordinary, unprovisioned place; its chat
copy is deleted, stored chats stay in MC's record. It can never be sealed
again (the flag is set only at creation). Operators and viewers get 403; a
container that stays gives 409 `not_removed` and changes nothing.

## Known limits

- **Restart / recreate** buttons of the fleet act on `mc-agent-<slug>`; use
  stop and start for a sealed place.
