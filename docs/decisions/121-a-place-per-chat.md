# ADR-121 — A place per chat

**Status:** Accepted (2026-12-25, operator decisions D1–D5). The way out (§4) and the install path (§8) are technical choices of the development lead; the operator has not seen them. · Decides the gate of ADR-117 §12.3 · uses ADR-114's isolation primitive with a profile of its own, ADR-114 unchanged · builds on ADR-119 §2 and ADR-094 decision 7 · names a boundary with ADR-111 F2 (§8)
**Date:** 2026-12-25
**Scope:** Architecture/Direction · Security · Infra/Runtime · Docker · Backend/DB · Backend/Services · Frontend/Chat

> **[O]** decided by the operator · **[T]** technical choice · **[A]**
> assumption, proven in the step named · **Measured** = by hand on 2026-12-25
> in throwaway containers, removed afterwards.

## Context

ADR-117 §12 decided that **every chat gets its own isolated place [O]**; its
gate §12.3 asks whether places start fast enough and fit in memory.

Today (checked in the code):

- A chat runs in its agent's container, named from the agent's slug
  (`backend/app/services/acp_chat_transport.py`) and sharing its folder,
  token and network with the agent's other chats.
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

Measured:

| Probe | Result |
|---|---|
| One place from today's omp image, 1 GiB / 1 CPU limit | ready in 2.8–3.8 s (once 7.4 s); idle 202–236 MiB; working at most 240 MiB; four working at most 939 MiB together |
| Pause / stop and start | paused: 235 MiB stay taken, ready in 0.2 s, an open stream loses nothing; stop 10.2 s, start → ready 3.8 s, the conversation goes on |
| Tools behind a proxy URL (probe door on a network, **not** a socket) | curl, git over https, pip, npm, Python, Chromium, omp work; Node `fetch` only with `NODE_USE_ENV_PROXY=1`; no ssh |
| Model stream torn | curl reported success after 20 of 100 parts; omp 18.14.2 treats a stream without `finish_reason` as an error and asks the model to continue |
| Non-root agent user, five capabilities on the container | the agent has none (`CapEff 0`); MC with `docker exec -u 0` installs `jq` in 2 s |
| Long-lived `docker exec -i` channel (host command line) | 120 KB per round: median 0.7 ms; writable layer 113 MB per place |

ADR-114 found that **an internal Docker network is not closed** (the Docker
VM answers on every network's gateway); see Alternatives.

## Decision

### 1. One place per new chat [O]

1. **D1.** Every **new** chat gets its own place: one container from one
   template, its own folders, its own way out. It starts by itself, sleeps
   after about 10 minutes of quiet, and is off after about two hours —
   **never while something runs or somebody watches.** Files and the chat
   stay. While it starts, the chat says "Starting its computer …".
2. **[T]** Table `places` (id, chat, state, slot, last used, GitHub switch)
   and `chats.place_id`, behind the setting `places_per_chat` (default off).
   `chat_place.place_of` stays the one function from chat to place (ADR-117
   §12); `chat_attachment_shelf.shelf_of` changes only inside (ADR-119 §2).
3. **[T]** Every changing Docker call goes through `docker_gateway.py`
   (ADR-094 decision 7), so a self-update drain holds places back too.

### 2. Life and one lock [T]

```
 new chat ──first message──► starting ──ready──► on ◄──message── paused
                                │                 │  ~10 min quiet  ▲
                            2 failures            └──────────────────┘
                                ▼                 │ ~2 h quiet
                     "Computer does not start"    ▼
                                                 off (container gone, slot free;
                                                      folders and chat stay)
```

- **One lock per place**, taken by sending, the quiet clock, turning off,
  installing and deleting. Under it the manager checks again before pause or
  off: no turn, empty queue, no open request, nobody watching. Sending wakes
  a paused place first, so no `docker exec` hits it (today: HTTP 502,
  `routers/agent_chat.py`). **[A]** A Postgres advisory lock (P5).
- **D3 [O].** All places busy: a chat waits ("Waiting for a free computer —
  N chats are working") and starts by itself. **[A]** First limit: 6 working
  places in about 5.5 GiB (measured: Docker 9.7 GiB, live stack 2.65 GiB;
  assumed: 1.5 GiB headroom); if full, the longest-sleeping place goes off.
- **An open turn after a crash has one writer,** the adapter: its next start
  closes it as `interrupted` (ADR-117 §2.3; `acp_chat.py`, `close_left_open`).
  With `restart: no`, the manager starts such a place once, waits for
  `turn_ended`, and turns it off. MC never writes the journal itself.

### 3. What the operator sees [O]

**D2.** The chat menu gets **Files** (`/workspace/files`, outlives the place)
and **Computer**: the state ("On — sleeps by itself when it is quiet"), the
switch **GitHub access**, and **Turn off now** ("files and chat stay").

### 4. The way out: no network, one socket [T]

A place runs with `network_mode: none`; its only way out is one Unix socket
to the egress guard (ADR-114's primitive). It closes the gateway listeners
instead of scanning for them and needs no addresses (Alternatives).

**A place is not sealed.** It shares the primitive, not the policy:

| | Sealed workload (ADR-114) | Place of a chat |
|---|---|---|
| Profile | `sealed.reader`: two upstreams, method + exact path | `place`: `mc`, `model` **and the internet** |
| Host folders, root file system | none; read-only | its own folders (§7); writable |
| `place` profile | never | always |
| Credentials inside | none | the GitHub key, only when switched on (§5) |
| Life | long, set by the operator | one per chat, made and removed by MC |

- **Inside.** The entrypoint starts the `socat` forwarder (loopback → socket)
  before the harness, as `docker/mc-sealed/seal-entrypoint.sh` does. Tools
  get `HTTPS_PROXY`, `HTTP_PROXY`, `NODE_USE_ENV_PROXY=1` and the MC and
  model base URLs as path prefixes. The forwarder runs as the agent's user
  (killing it hurts only the place). **Fail closed:** forwarder dead →
  container exits → §2's open-turn rule.
- **Slots.** Recreating the guard for every new place would end every running
  stream. So the guard is created with a fixed number of **socket slots**
  (volumes `mc-place-slot-<k>`, one listener each), as ADR-114 §3 foresaw for
  short-lived kinds. A place takes a free slot and mounts only that volume,
  read-only. The guard reloads the slot-to-place binding **without a restart**
  (new). A slot is reused only after `docker inspect` shows the old container
  gone. The slot count is the place limit of §2.
- **Profile `place`.** Internet through `CONNECT` and plain proxy requests:
  resolve once, check **every** address with `address_classify.py`, connect
  to exactly that address. Private, tailnet, link-local and host addresses
  are refused, fixed and never a parameter (ADR-114 §5); a home-network
  switch later needs its own ADR. `mc`: agent routes of `/api/v1/…`, never
  `/api/v1/internal/*`. `model`: the address from the runtime registry for
  this chat. A torn model stream is closed hard toward the place and logged
  as `model_stream_torn`. One audit line per request (ADR-114 §6).
- **Start check, every start.** Inside, before the harness: every interface
  but `lo` down and without address, routing tables empty, one call through
  the socket succeeds. Outside, at start and on the health cycle:
  `keys(NetworkSettings.Networks) == {none}` (ADR-114: `disconnect none` +
  `connect bridge` works while `NetworkMode` still says `none`), plus mounts,
  capabilities and limits against the template (`check_sealed_inspect`). A
  mismatch stops the place.
- **Into the place** only `docker exec` through the socket proxy; later the
  screen and taking over as one long-lived `exec` channel. **Open:** a dev
  server inside a place (a page for the phone) has no way in yet.
- **Entry gate of P4.** Not measured over the socket yet: curl, git over
  https, pip, npm, Node `fetch` and WebSocket, Chromium, `apt` as root
  through `exec` (§8), a streamed model answer (SSE), a torn stream. P4 builds
  nothing until each has passed **over the socket, by hand, in throwaway
  `network none` containers.** If one that matters fails, this ADR comes
  back for a decision; no silent fallback to a network.

### 5. Token and keys [T]

- Each place has a token that may act **only on its own chats**; the place
  check on the `agent/me/chats` routes is built in P2. The token lives in the
  vault under its own provider (as `mc-sealed` does, `sealed_places.py`) and
  in the guard, which adds it to `mc` requests. **The place holds no MC
  token,** only the guard's placeholder, which the guard drops (`headers.py`).
- **D4 [O].** GitHub access is a switch per chat, **off by default.** The
  guard cannot add a key inside an https tunnel, so only a place whose switch
  is on gets the key, as a read-only file.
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
`/workspace/files` as long as the chat. No place starts below 30 GB free on
the host or 10 GB in Docker; a card above 5 GB per place **[A]**. After 30
days unused a place's folders go (never unsaved git work, never Files without
the operator's yes) — **live before the first place is 30 days old.**

### 8. Installing programs

**D5 [O].** A chat may install programs with full rights inside its own
place, without asking each time. Programs are throw-away; files stay (the
operator's model: a hosted bot product with administrator rights on its
computer by default).

**[T] How.** That product walls each user off in a micro-VM; a place here
shares the kernel with the rest of the stack. So the agent stays without
root, and MC does the root part:

- `mc install <package>` asks MC (an agent route through the guard's `mc`
  upstream, under the place lock). MC checks the name, logs it, and runs
  `apt-get install` as root in that place through the `exec` channel
  (`docker exec -u 0`). Debian sources only, through the guard socket.
- A small `sudo` / `apt` wrapper in the image sends the usual commands
  (`sudo apt-get install x`, `sudo apt install x`, `apt install x`) to
  `mc install`, so the agent works as it is used to. Any other `sudo`
  command is refused with one sentence that says what works.
- Programs live in the writable layer and go at off (§2); folders stay.

**What a bad package can still do, inside its own place:** its setup script
runs as root there. It can change every file of the place — the working
folder, Files, and the session and journal folder on the host, so it can
write false entries into **its own** chat — and replace programs the agent
runs later, until the place is off. It can use the guard as the agent can,
and read the GitHub key if that switch is on. **[A]** It gets no further: no
network, no other place, no read-only mount, no Docker, no MC token. Root
offers more kernel surface than a non-root user. This is not an ADR-111 F2
install: it adds nothing to MC or to other chats.

### 9. Moving over [O]

New chats first. The long-running existing chat moves **last**, after three
clean nights; the old way stays until then.

### 10. Steps and proofs

| Step | Content | Proof |
|---|---|---|
| P0 | this ADR | review, decision-docs test |
| P1 | `places`, `chats.place_id`, setting (off); the only migration | up and down; nothing changes with the setting off |
| P2 | place token, own chats only (the missing place check), held by the guard | token of place A refused on a chat of place B; sabotage: drop the check → red |
| P3 | image place mode: forwarder, proxy variables, placeholder token, no shared env file, inside check | `docker inspect` shows no secret; forwarder killed → container exits |
| P4 | guard: profile `place`, slots, reload without restart, torn-stream rule — **after the entry gate of §4** | allow/deny matrix with every address form and IPv6; slot reused only after the old container is gone; real omp against a probe model that hangs up |
| P5 | manager: template, slots, start/pause/off/delete, the lock, outside check, Files, `mc install` and the wrapper, reconcile after restart | four throwaway places: pause, off, a message racing the quiet clock, a killed place closed as `interrupted`, `connect bridge` stops the place |
| P6 | the chat finds its place; starting and waiting lines; way back "read only" | the operator's click path on a phone, DE and EN |
| P7 | disk guard and the 30-day rule | live before day 30 |

Then two weeks of counters (starts, failures, waits, torn streams).

### 11. Failures and the way back

- **Guard down:** every place offline at once, the chat shows "model
  unreachable" (ADR-114 §7). It is recreated (image, more slots) only while
  no chat works. **A place does not start:** two tries, then "Computer does
  not start"; the message stays queued. **No free slot or low disk:** the
  chat waits, or no new place starts and one message says why. **Docker or
  host restart:** rows, slots and containers reconciled; places come back off.

**Way back:** setting off — new chats as today. Chats that had a place stay
readable (ADR-117 §1) and offer "Continue in a new chat", tried once in P6.
`places` goes only when no chat points to it.

## Alternatives

- **An internal network per place with a fixed subnet and a door on each**
  (the first plan) → rejected: the Docker host's listeners answer on every
  gateway (ADR-114), so "out only through the door" would not hold; and each
  network needs addresses that never collide with the operator's (Docker's
  own pools collided once and cut every container off).
- **One shared internal network, traffic between containers off** → rejected:
  measured, it blocks the door too. **A guard per place** → N more containers.
- **A door program of its own, or Squid** → rejected: a second way out beside
  the guard (AGENTS.md), no MC audit line.
- **A one-time start secret** → rejected: can lock the place out, protects
  nothing once it runs.

## Changing it later (ADR-093)

Chat menu (Computer, Files) and setting `places_per_chat`; limits, slots,
quiet times and disk values are constants changed by a measured PR.

## Consequences

### Positive
- No chat sees another's files or keys; the bootstrap secret, the MC token
  and (unless switched on) the GitHub key leave the containers.
- No network in a place; one isolation primitive for sealed workloads and
  places; ADR-117 §12.3 answered (start under 4 s, 0.2–0.24 GiB a place).

### Negative
- **Memory** 0.2–0.24 GiB per place, also paused (about 0.7 GiB with desktop
  and browser): chats will wait. **Disk** 113 MB per running place until
  omp's parts move into the image. **First message** about 3–4 s longer.
- **The guard is a single point of failure** for all places, now parsing
  hostile traffic to the internet, with one listener and identity per slot.
  It sits on the MC network next to the database (ADR-114 §2); a narrower
  network for it is a later step.
- **A forwarder per place**; **only proxy-aware traffic** (no raw TCP/UDP, no
  ssh); **not measured over the socket yet** (§4); **root during installs** (§8).

## Open

Nothing for the operator. Open for the build: a dev server's way in (§4). Assumptions: Docker events
reach the backend (`EVENTS` unset in `docker-compose.yml`; P5); `exec` through
the socket proxy is as fast (P6); slot reload without restart (P4); 1.5 GiB
headroom (P5); other packages need `CHOWN`/`FOWNER` (P5).

## References

Files named above · ADR-094, ADR-111, ADR-114, ADR-117, ADR-119
