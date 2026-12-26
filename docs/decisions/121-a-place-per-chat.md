# ADR-121 — A place per chat

**Status:** Accepted (2026-12-25, operator decisions D1–D5). The way out (§4) and the install path (§8) are technical choices of the development lead; the operator has not seen them. · Decides the gate of ADR-117 §12.3 · uses ADR-114's isolation primitive with a profile and a guard service of its own; for places only, takes up the volume sub-path that ADR-114 rejected for older Engines (§4); ADR-114's own design unchanged · builds on ADR-119 §2 and ADR-094 decision 7 · names a boundary with ADR-111 F2 (§8)
**Date:** 2026-12-25
**Scope:** Architecture/Direction · Security · Infra/Runtime · Docker · Backend/DB · Backend/Services · Frontend/Chat

> **[O]** operator decision · **[T]** technical choice · **[A]** assumption,
> proven in the step named · **Measured** = by hand, 2026-12-25, throwaway.

## Context

ADR-117 §12 decided that **every chat gets its own isolated place [O]**; its
gate §12.3 asks whether places start fast enough and fit in memory. Today
(checked in the code):

- A chat runs in its agent's container (`services/acp_chat_transport.py`),
  sharing folder, token and network with the agent's other chats.
- `/api/v1/internal/bootstrap` checks one shared secret, held by every agent
  container (`docker/docker-compose.agents.example.yml`), then answers for
  **any agent name** with its token and the GitHub key (`routers/internal.py`).
- The routes a chat daemon calls, `/api/v1/chat-record/agent/me/chats/…`
  (`backend/app/routers/chat_record.py`), accept any agent token for its own
  agent's chats. **There is no check per place yet** (built in P2).
- The ADR-114 guard (`backend/app/egress_proxy/`) listens only on Unix
  sockets, one per workload (`server.py`), refuses `CONNECT`
  (`request_hygiene.py`), is recreated when its workloads change
  (`services/sealed_workloads.py`), and drops a fixed placeholder token while
  adding the real one itself (`headers.py`).
- The chat daemon and the browser relay use the MC token only as a `Bearer`
  header (`docker/omp-bridge/acp_chat_pool.py`, `cdp_relay.py`).
- An internal Docker network is not closed: the Docker VM answers on every
  network's gateway (ADR-114).

Measured:

| Probe | Result |
|---|---|
| One place from today's omp image, 1 GiB / 1 CPU limit | ready in 2.8–3.8 s (once 7.4 s); idle 202–236 MiB; working at most 240 MiB; four working at most 939 MiB together |
| Pause / stop and start | paused: 235 MiB stay taken, ready in 0.2 s, an open stream loses nothing; stop 10.2 s, start → ready 3.8 s |
| Tools behind a proxy URL (probe door on a network, **not** a socket) | curl, git over https, pip, npm, Python, Chromium, omp work; Node `fetch` only with `NODE_USE_ENV_PROXY=1`; no ssh |
| Model stream torn | curl reported success after 20 of 100 parts; omp 18.14.2 treats a stream without `finish_reason` as an error and asks the model to continue |
| Non-root agent user, five capabilities on the container | the agent has none (`CapEff 0`); MC with `docker exec -u 0` installs `jq` in 2 s |
| Long-lived `docker exec -i` channel (host command line) | 120 KB per round: median 0.7 ms; writable layer 113 MB per place |

## Decision

### 1. One place per new chat [O]

1. **D1.** Every **new** chat gets its own place: one container from one
   template, its own folders, its own way out. It starts by itself, sleeps
   after about 10 minutes of quiet, and is off after about two hours — **never
   while something runs or somebody watches.** Files and the chat stay. While
   it starts, the chat says "Starting its computer …".
2. **[T]** Table `places` (id, state, image, last used, GitHub switch) and
   `chats.place_id` (unique, the only link between the two), behind the
   setting `places_per_chat` (default off). `chat_place.place_of` stays the
   one function from chat to place (ADR-117 §12);
   `chat_attachment_shelf.shelf_of` changes only inside (ADR-119 §2).
3. **[T]** Every changing Docker call goes through `docker_gateway.py`
   (ADR-094 decision 7), so a self-update drain holds places back too.

### 2. Life and one lock [T]

```
 new chat ──first message──► starting ──ready──► on ◄──message── paused
                                │                 │  ~10 min quiet  ▲
                            2 failures            └──────────────────┘
                                ▼                 │ ~2 h quiet
                     "Computer does not start"    ▼
                                                 off (stopped: memory free;
                                                      programs, folders, chat stay)
```

- **One lock per place**, taken by sending, the quiet clock, turning off,
  installing, renewing (held from remove to ready) and deleting. Under it the
  manager checks again before pause or off: no turn, empty queue, no open
  request, nobody watching. **Watching** = an open live stream of this chat,
  kept as a lease that expires when the stream ends; taking it takes the lock,
  so it cannot slip in between check and stop. **Turn off now** is the
  operator's word: it skips the watching check, never a running turn. Sending
  first brings a paused **or off** place to ready, so no `docker exec` hits a
  sleeping one (today: HTTP 502, `routers/agent_chat.py`). **[A]** A Postgres
  advisory lock (P5).
- **D3 [O].** All places busy: a chat waits ("Waiting for a free computer — N
  chats are working") and starts by itself. **[A]** First limit: 6 places that
  hold memory, **on and paused counted together**, in about 5.5 GiB (measured:
  Docker 9.7 GiB, live stack 2.65 GiB; assumed: 1.5 GiB headroom). Counting
  and reserving is one step under one global lock, and a starting place
  counts. Nobody waits for a place's lock while holding the global one (a busy
  place is skipped), so the two cannot block each other. If full, the
  longest-paused place **nobody watches** goes off before a new one starts; if
  there is none, the chat waits.
- **An open turn after a crash has one writer,** the adapter: its next start
  closes it as `interrupted` (ADR-117 §2.3; `acp_chat.py`, `close_left_open`).
  With `restart: no`, the manager starts such a place once, waits for
  `turn_ended` with a time limit, and turns it off either way; if the limit
  passed, the next start closes the turn. MC never writes the journal itself.
- **A model or runtime change keeps the programs (P6).** The chat's row
  changes and the guard's list follows at once (it sets the model of every
  request); the place is turned off once no turn or install runs, and its
  entrypoint asks MC at every start for the model, window, output and
  thinking cap (a place-token route through the guard, values checked by
  name; one deadline of seconds for the whole question, and any broken
  answer counts as none: last start's values, else the container's
  environment; a model name has one grammar, the switch's). A running turn
  is never cut: "wait and try again". A refused turn off is tried again by
  MC's round: only a chat's newest switch counts, and a chat without a
  session (no switch row) is caught by comparing what its place was told
  at its start with what it should run with, once per start.
- **A daemon that does not answer is turned off (P6).** Counted only while
  MC asks and its container runs: three asks or more in a row, over ten
  minutes, no gap above five (Docker or Redis that do not answer count
  nothing); any answer, a start or an unpause clears it. Neither a watcher
  nor MC's round keeps it on. The first time, what waits stays with MC and
  the round starts the place again; what still waits at the next silence is
  lost (`place_silent`), so the place is not started again for it. Nothing
  is weighed before the place is off (a refused turn off leaves it on, and
  it may answer); then, under the place's lock, only what still waits, and
  only after the place was really started again since the last one. A
  message is remembered by its row and its attempt: one sent again is a new
  try. An archived chat's open window holds no place.

### 3. What the operator sees [O]

**D2.** The chat menu gets **Files** (`/workspace/files`, outlives the place)
and **Computer**: the state ("On — sleeps by itself when it is quiet"), the
switch **GitHub access**, and **Turn off now** ("files and chat stay").
The view reads all of it from the chat's state document (`place`, P6): the
state, what waits and whether a computer is free, the switch, when it was last
made new (`places.renewed_at`, so the chat says that programs went, on every
device and after a reload) and a running install. Each change of the row's
state wakes the chat's open streams, whoever made it.

### 4. The way out: no network, one socket [T]

A place runs with `network_mode: none`; its only way out is one Unix socket
to the egress guard (ADR-114's primitive). It closes the gateway listeners
instead of scanning for them and needs no addresses (Alternatives).

**A place is not sealed.** It shares the primitive, not the policy:

| | Sealed workload (ADR-114) | Place of a chat |
|---|---|---|
| Profile | `sealed.reader`: two upstreams, method + exact path | `place`: `mc`, `model` **and the internet** |
| Host folders, root file system | none; read-only | its own folders (§7); writable |
| Credentials inside | none | the GitHub key, only when switched on (§5) |
| Life | long, set by the operator | one per chat, made and removed by MC |

- **Inside.** The entrypoint starts the `socat` forwarder (loopback → socket)
  before the harness, as `docker/mc-sealed/seal-entrypoint.sh` does. Tools get
  `HTTPS_PROXY`, `HTTP_PROXY`, `NODE_USE_ENV_PROXY=1` and the MC and model
  base URLs as path prefixes. The forwarder runs as the agent's user (killing
  it hurts only the place). **Fail closed:** forwarder dead → container exits
  → §2's open-turn rule.
- **One socket volume, a folder per place.** The place guard mounts
  `mc-place-sockets` whole; a place mounts only its folder
  (`volume-subpath=<place>`), read-only. The guard makes the folder before the
  place exists and opens its socket (`0666`) **without a restart.** Measured
  (2026-12-25, Engine 29.2.1, API 1.53): each place has its own identity, sees
  only its socket, cannot write beside it; the socket survives a place
  stop/start and a guard restart. So the place limit is a plain setting.
  ADR-114 rejected sub-paths for older NAS Engines; they need API 1.45 (Engine
  26), and the repo names no minimum today (`install.sh` checks only that
  `docker compose` exists). **Places need API 1.45+;** on older Engines the
  setting stays off and says why.
- **Its own guard.** A second guard service, same code and image, profile
  `place` only, on `mc-place-door` (internal: it and the backend,
  `172.30.98.0/28`) and `mc-place-out` (internet and model, `172.30.97.0/28`);
  fixed subnets beside the fixed `cdpnet`. No database, Redis or vector store
  by network: a fault under place load leaves the sealed guard running, and a
  hole in `CONNECT` does not sit next to the database.
- **Profile `place`.** Internet through `CONNECT` (port 443 only) and plain
  proxy requests (port 80 only), any other port refused: resolve once, check
  **every** address with `address_classify.py`, connect to exactly that
  address. Only IPv4 is dialled: a device at home can have a public IPv6
  address, so no address rule could keep a place away from it. Private,
  tailnet, link-local and host addresses are refused, fixed
  and never a parameter (ADR-114 §5); a home-network switch later needs its
  own ADR. `mc`: a reviewed list of method + exact path, as in ADR-114, never
  a prefix; the one variable part is a chat id (a UUID, one segment), which
  the backend's place check decides on; dot segments and encoded slashes are
  refused, everything not listed too (`/api/v1/internal/*` above all).
  `model`: the address from the runtime registry for this chat, and only the
  inference calls (method + exact path). A torn model stream is closed hard
  toward the place and logged as `model_stream_torn`. One audit line per
  request (ADR-114 §6).
- **Start check, every start.** Inside, before the harness: every interface
  but `lo` down without address, routing tables empty, a call through the
  socket works. Outside, also on the health cycle:
  `keys(NetworkSettings.Networks) == {none}` (ADR-114: `NetworkMode` can lie),
  mounts, capabilities and limits as the template (`check_sealed_inspect`). A
  mismatch stops the place.
- **Into the place** only `docker exec` through the socket proxy; later the
  screen and taking over as one long-lived `exec` channel. **Open:** a dev
  server inside a place (a page for the phone) has no way in yet.
- **Entry gate of P4.** Tried by hand on 2026-12-25 over the socket with a
  probe guard, in a `network none` container of the omp image: curl, git, pip,
  npm, Node 24 `fetch` and WebSocket, Chromium, `apt` as root, a whole and a
  torn stream passed; private, tailnet, link-local, mapped and numeric
  addresses and port 22 were refused. **Still open**, and P4 builds nothing
  until each has passed the same way: omp against the real model, a name that
  resolves to a private address, and MC's own Docker calls passing the volume
  sub-path through. If one fails, this ADR comes back for a decision; no
  silent fallback to a network.

### 5. Token and keys [T]

- Each place has a token that may act **only on its own chats**; the place
  check on the `agent/me/chats` routes is built in P2. Besides them it opens
  one more route, `mc install` for its own place (§8, P5). The backend refuses
  it on every other route, so the guard's list is not the only wall. The token
  lives in the vault under its own provider (as `mc-sealed` does,
  `sealed_places.py`; the secrets page lists neither, counts them in one line
  and refuses to write them, `managed_secret`) and in the guard, which adds it to `mc` requests. **The
  place holds no MC token,** only the guard's placeholder, which the guard
  drops (`headers.py`).
- **D4 [O].** GitHub access is a switch per chat, **off by default.** The
  guard cannot add a key inside an https tunnel, so only a place whose switch
  is on gets the key, as a read-only file. **Changing the switch renews the
  place at once**, also while it is on, under the lock; during a turn the menu
  asks to stop the turn first (a mount outlives `docker stop`), and every
  start compares the mounts with the switch. The menu says that programs go.
  Off cannot take back what an agent copied while it was on: the renewal
  removes copies in the container, not in the chat's folders. The menu says
  that too, and that only a new key ends such a copy.
- No bootstrap secret, shared environment file or subscription token in a
  place; `/internal/bootstrap` goes with the old agents.

### 6. Rights [T]

`cap_drop ALL` plus `DAC_OVERRIDE SETUID SETGID CHOWN FOWNER`;
`no-new-privileges`; `pids_limit 512`; a memory limit; `restart: no`; no
Docker socket; no `env_file`. The agent runs as the image's non-root user
(`docker/omp-bridge/Dockerfile`) and has no capabilities (measured); only
MC's own `docker exec -u 0` holds the five (for §8).

### 7. Folders and disk [T]

`~/.mc/places/<id>/work` → `/workspace` and `~/.mc/places/<id>/omp`
(sessions, journal) live until cleanup; the chat's files folder →
`/workspace/files` as long as the chat. **What a place wrote is hostile to
  the host:** a link in these folders can point at another chat. MC opens
  files there (Files, attachments, journal, cleanup) without following links
  and only below the place's own folder. No place starts below 30 GB free on
the host or 10 GB in Docker; a card above 5 GB per place **[A]**. After 30
days unused a place's folders go (never unsaved git work, never Files without
the operator's yes) — **live before the first place is 30 days old.**

### 8. Installing programs

**D5 [O].** A chat may install programs with full rights inside its own
place, without asking each time; programs are throw-away, files stay (modelled
on a hosted bot product). **[T]** That product walls each user off in a
micro-VM; a place here shares the kernel with the stack. So the agent stays
without root, and MC does the root part:

- `mc install <package>` asks MC (an agent route through the guard); MC checks
  the name, logs it, and runs `apt-get install` as root through `docker exec
  -u 0`, outside the agent's folders (`HOME=/root`, `/`: a setup script in
  Python would else run the agent's own modules as root). Debian sources, through the socket. It never asks (`noninteractive`)
  and has a time limit. The route starts the install and answers at once; the
  agent asks for the result until it is there (an install takes longer than
  the guard gives one MC request, and a cut connection loses nothing).
- **Its own lock, not the place lock.** An install takes minutes and a message
  to the chat holds the place lock while it is sent, so the message would
  wait. Instead one install lock per place is held for the whole install; the
  place lock only for the moment that sees the place is on. Pause, renew, the
  GitHub switch and the quiet clock's Turn off refuse while an install runs.
  Delete ends it first. The operator's Turn off: while a turn runs and the
  daemon answers, it is refused as before and the install is not touched;
  otherwise it ends the install first. Order: install lock, then place lock;
  nobody waits for an install lock while holding a place lock.
- At the limit, on Turn off, on delete and after a backend restart MC ends it;
  the time limit runs inside the place (`timeout`), so it holds without the
  backend, and what a dead backend left is ended by the next one that looks
  (its lock went with its connection) before it acts on the place. While it
  runs, MC watches disk and layer and ends it at the limit. MC refuses an
  install while the place's writable layer is above its size limit or the
  disk is low (§7).
- A `sudo` / `apt` wrapper in the image sends `sudo apt-get install x`, `sudo
  apt install x` and `apt install x` there; any other `sudo` is refused with
  one sentence that says what works.
- Installed programs live in the writable layer; a script in `/workspace` is a
  file, stays like one, and is no more trusted than any other. **Off** is
  `docker stop` without removal, so they survive (measured: a root-written
  file in `/usr/local/bin` outlives stop and start). They go only when the
  place is **renewed** (removed and made again): new image, GitHub switch
  changed, chat deleted, or 30 days unused. Every start from off compares the
  container's image with the template and renews before it starts; a new image
  never renews a running place. The chat says when a renewal took programs
  away.

**What a bad package can still do, inside its own place:** its setup script
runs as root there. It can change every file of the place — the working
folder, Files, and the session and journal folder on the host, so it can write
false entries into **its own** chat — and replace programs the agent runs
later, until the place is renewed. It can use the guard as the agent can, and
read the GitHub key if that switch is on. **[A]** It gets no further: no
network, no other place, no Docker, no MC token, no write to its read-only
mounts (socket folder, key). Root offers more kernel surface than a non-root
user. This is not an ADR-111 F2 install: it adds nothing to MC or to other
chats.

### 9. Moving over [O]

New chats first. The long-running existing chat moves **last**, after three
clean nights; the old way stays until then.

### 10. Steps and proofs

| Step | Content | Proof |
|---|---|---|
| P0 | this ADR | review, decision-docs test |
| P1 | `places`, `chats.place_id`, setting (off); the only migration | up and down; nothing changes with the setting off |
| P2 | place token, own chats only (the missing place check), held by the guard | token of place A refused on a chat of place B and on every route outside the short list of §5; sabotage: drop the check → red |
| P3 | image place mode: forwarder, proxy variables, placeholder token, no shared env file, inside check | `docker inspect` shows no secret; forwarder killed → container exits |
| P4 | place guard service on its two networks; profile `place`; a socket per place without restart; torn-stream rule — **after the entry gate of §4** | allow/deny matrix with every address form and IPv6, and with `/internal/*` as dot segments, encoded and doubled slashes; `CONNECT` to port 22 and a model path outside inference refused; the guard cannot reach the database or Redis; real omp against a probe model that hangs up |
| P5 | manager: template, socket folder, start/pause/off/renew/delete, the lock, outside check, Files, `mc install` and the wrapper, reconcile after restart | throwaway places: pause; off → message; a message racing the quiet clock and racing a renewal; an open chat without messages stays on; a viewer racing the quiet clock; Turn off now while watched; two starts for the last free place; a link to another place's folder is not followed, by reading, writing or deleting; a package that never finishes is ended; an install above the size limit is refused, one that grows past it is ended; Turn off, delete and a backend restart during an install; an adapter that never closes its turn; a start with a full house against a send to the longest-paused place; more paused places than the limit; image changed while off; GitHub switched off → key gone; a killed place closed as `interrupted`; `connect bridge` stops the place; `mc install jq` as the agent, a bad name and other `sudo` refused, program there after off and gone after renewal; `exec` round trip through the socket proxy measured |
| P6 | the chat finds its place; starting and waiting lines; way back "read only" | the operator's click path on a phone, DE and EN |
| P7 | disk guard (folders and writable layers) and the 30-day rule | live before day 30; low disk refuses a start; a folder with unsaved git work and Files stay |

Then two weeks of counters (starts, failures, waits, torn streams).

### 11. Failures and the way back

- **Place guard down:** all places offline, "model unreachable" (ADR-114 §7);
  sealed workloads go on. **No start:** two tries, then "Computer does not
  start", the message stays queued. **Limit or low disk:** the chat waits /
  one message. **Docker restart:** rows and containers reconciled, places off.

**Way back:** setting off — new chats as today; chats with a place stay
readable (ADR-117 §1) with "Continue in a new chat" (tried in P6).

## Alternatives

- **An internal network per place with a door on each** (the first plan) →
  rejected: the Docker host's listeners answer on every gateway (ADR-114);
  and each network needs addresses that never collide with the operator's
  (Docker's own pools collided once and cut every container off).
- **A shared network with traffic between containers off** blocks the door
  too (measured). **A guard per place:** N more containers. **Socket slots /
  a guard recreate per place / the sealed guard:** a fixed count / every new
  chat ends all streams / an internet hole beside the database.
- **A door program of its own, or Squid** → rejected: a second way out
  (AGENTS.md). **A one-time start secret** → can lock the place out.

## Changing it later (ADR-093)

Chat menu (Computer, Files) and setting `places_per_chat`; the place limit,
quiet times and disk values are constants changed by a measured PR.

## Consequences

### Positive
- No chat sees another's files or keys; no bootstrap secret, MC token or
  (unless switched on) GitHub key in a container; no network in a place;
  ADR-117 §12.3 answered (start under 4 s, 0.2–0.24 GiB a place).

### Negative
- **Memory** 0.2–0.24 GiB per place, also paused (about 0.7 GiB with desktop
  and browser): chats will wait. **Disk:** each place keeps its writable
  layer (113 MB plus its programs) until renewed; P7 counts it. **First
  message** after off about 3–4 s longer.
- **The place guard is a single point of failure** for all places and parses
  hostile internet traffic; one more service and two fixed subnets that
  must not collide with other networks.
- **A forwarder per place**; **only proxy-aware traffic** (no raw TCP/UDP, no
  ssh); **three probes over the socket still open** (§4); **root during installs** (§8).

## Open

Nothing for the operator. Open for the build: a dev server's way in (§4).
Assumptions: Docker events reach the backend (`EVENTS` unset; P5); `exec`
through the socket proxy is as fast (P5); 1.5 GiB headroom and `CHOWN`/`FOWNER`
for other packages (P5).

## References

Files named above · ADR-094, ADR-111, ADR-114, ADR-117, ADR-119
