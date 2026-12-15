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
   allow-list in the harness (`tool_allowlist`), not a container place, no
   runtime, a model target off the LAN/tailnet;
2. rotates the place's token; stores it in the vault under provider
   `mc-sealed` (never `mc-agent`, which `/internal/bootstrap` serves) and as
   one line `MC_TOKEN_<SLUG>=…` in `docker/.env.agents` (a symlink is kept);
3. renders `docker/docker-compose.agents.yml` with every provisioned sealed
   place: service `mc-sealed-<slug>`, service `egress-guard`, volumes, and
   writes `docker/egress/bindings.json` (no secret).

Nothing is started. `GET /api/v1/agents/<id>` shows `provision_status:
provisioned`.

## 4. Start

```bash
curl -sS -X POST <mc>/api/v1/agents/<id>/start -H "Authorization: Bearer <op-token>"
```

Compose up of `egress-guard` and `mc-sealed-<slug>`, then the outside check
(`docker inspect`): a violation stops the container again and the route
answers 502. From then on the backend's health cycle (every 60 s) repeats the
outside check and reads the exit code of a stopped place.

`scripts/start-all.sh` regenerates `docker/.env.agents` from both vault
providers and starts the place with the fleet.

## 5. Verify

Each check has one expected result.

| What | Command | Expected |
|---|---|---|
| seal check passed | `docker logs mc-sealed-<slug> 2>&1 \| grep -m1 '"seal_check"'` and `docker inspect -f '{{.State.Status}}' mc-sealed-<slug>` | `{"seal_check": "ok", "code": 0, …}`, `running` |
| outside check | `docker compose -p mission-control exec -T -u mcuser backend python -m app.services.sealed_places watch <slug>` | the place with `"state": "running"` |
| MC sees it sealed | `docker exec mc-sealed-<slug> python3 -c "import json,urllib.request as u; r=u.Request('http://127.0.0.1:18080/mc/api/v1/agent/me', headers={'Authorization':'Bearer mc-sealed-placeholder'}); print(json.load(u.urlopen(r))['sealed'])"` | `True` |
| seven tools | `docker exec mc-sealed-<slug> python3 -c "import asyncio; from fastmcp import Client; c=Client('/opt/mc-seal/omp/mc-mcp.py'); exec('async def m():\n async with c:\n  print(len(await c.list_tools()))'); asyncio.run(m())"` | `7` |
| a model answer through the guard | `docker exec -w /work mc-sealed-<slug> timeout 180 omp -p --hook /opt/mc-seal/omp/seal-gate.mjs --model "mc-openai/$(docker exec mc-sealed-<slug> printenv OPENAI_MODEL)" --cwd /work --no-session "Reply with exactly the word READY."` | `READY`; the guard's audit (`docker exec mc-egress-guard tail -n 3 /var/log/mc-egress/audit.jsonl`) shows `POST /v1/chat/completions` allowed for `<slug>` |
| no token on the sealed side | see below | `0` three times |

The token check greps on the host, so the token never enters the sealed
container's process list:

```bash
TOKEN=$(grep '^MC_TOKEN_<SLUG>=' docker/.env.agents | cut -d= -f2-)
docker inspect mc-sealed-<slug> | grep -cF "$TOKEN"
docker exec mc-sealed-<slug> env | grep -cF "$TOKEN"
docker exec mc-sealed-<slug> tar -cf - --exclude=./proc --exclude=./sys -C / . 2>/dev/null | grep -acF "$TOKEN"
unset TOKEN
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
| 17 | harness | `place_check.py`: omp version, model settings, pins, provider lock or gate self-test |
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

Removes the container, renders the fleet file without the place (the guard
service and the bindings file go with the last place; otherwise the guard is
recreated without its binding), deletes the token line and the `mc-sealed`
vault secret, removes the volumes `mc-egress-<slug>` and
`mc-sealed-<slug>-omp`, clears the token hash and sets the row back to
`local`. It is idempotent. Archiving and then deleting the agent runs the same
steps.

Check: `docker ps -a --filter name=mc-sealed-<slug>` and `docker ps -a
--filter name=mc-egress-guard` are empty (the latter only when it was the last
place), `grep -c '^MC_TOKEN_<SLUG>=' docker/.env.agents` is `0`,
`grep -c 'mc-sealed-<slug>' docker/docker-compose.agents.yml` is `0`.

A sealed place never switches its runtime: remove it, set the runtime on the
row, provision and start it again.

## Known limits (PR 5)

- **Chat transcript in MC.** The chat daemon runs in the place and MC sends
  through `docker exec … acp_chat_ctl.py` into `mc-sealed-<slug>`, but MC's
  transcript import reads omp sessions from host folders, and a sealed place
  has only its named volume. Replies are therefore not imported into MC's chat
  record yet; the acceptance trial (S2) uses the commands above.
- **Held chat jobs** re-sent after a chat switch address `mc-agent-<slug>`
  (`acp_chat_chats` keeps only the slug there); further chats of a sealed
  place are not offered before S2.
- **Restart / recreate** buttons of the fleet act on `mc-agent-<slug>`; use
  stop and start for a sealed place.
