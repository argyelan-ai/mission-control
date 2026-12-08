# Mission Control — Vision: one system, many devices, one app

Direction set by the operator on 2026-12-07. This is the long-term target the
[roadmap](ROADMAP.md) works toward; it decides nothing about order or dates.
Deployment details come later, each with its own ADR.

## In one sentence

Mission Control is **one** system you install on any device. One device is the
**hub** (interface, database, tasks); every other device joins as a **worker**.
To the user it looks like one team.

```
          phone / desktop app
                  │
          ┌───────▼───────┐
          │      HUB      │   e.g. a cloud VPS, a Mac, a home PC
          │ UI · DB · work│   + its own workers (always included)
          └──▲────▲────▲──┘
             │    │    │      workers connect OUT to the hub
        ┌────┴┐ ┌─┴──┐ ┌┴─────┐  (no open port on the device)
        │ PC  │ │Mac │ │ GPU  │
        │ Win │ │    │ │ box  │
        └─────┘ └────┘ └──────┘
        worker  worker  worker + local models
```

## Principles

1. **One installer, three systems.** Windows, Linux and macOS. The same
   installer asks one question: "new hub" or "join an existing hub".
2. **A hub always has its own workers.** A single install is complete and
   useful on its own.
3. **Workers are optional and decentralised.** Any further device becomes a
   worker. It connects to the hub by itself (outbound only, like today's
   node-agent), so it works behind routers and firewalls.
4. **Simple for the user.** The interface shows only "Add device" (a one-liner
   or code to copy) and, per agent, "Runs on: [device]" — deploy or move an
   agent to a device. Containers, tokens and networking stay hidden.
5. **Safe by default.** Every worker gets its own token, revocable in the hub.
   Connections are encrypted. A worker sees only its own work, never other
   workers' secrets.
6. **Local AI counts.** A device with a GPU reports its models; agents on other
   workers can use them (harness × runtime stay cross-switchable).

## One app for everything

- The user opens **one app** and manages **everything** in it: agents, devices,
  work, chats.
- **Same picture on every device.** The app is only a window onto the hub; all
  data lives in the hub, nothing only on one PC.
- **Today a PWA, later native apps** (desktop and phone). Therefore every
  feature goes through the hub's stable API, never through browser-only
  tricks, so every client — web or native — can do the same.
- The app on a device can also offer that device as a worker. Configuration
  and management always happen centrally.

## Building blocks that exist (origin/main, 2026-12-07)

| Block | State |
|---|---|
| `install.sh` (Linux/macOS one-liner, prebuilt images) | exists |
| `setup.ps1` + Windows setup docs | exists (hub) |
| node-agent: self-registering, outbound only, own token | exists — telemetry and models only, no agents |
| "Add device" one-liner on the devices page | exists — for model boxes |
| Agents as containers | exists — only on the hub's machine |
| Several devices per runtime (ADR-096) | proposed |

**The main gap:** today agents run only on the hub's machine. The core step is
that the node-agent learns to start agent containers on its device and relay
their traffic to the hub.

## Words

"Head" already means something else in this repo (a short-lived session per
job, [ADR-085](decisions/085-head-per-job.md)). This vision says **hub** and
**worker device** to avoid a double meaning.

## Rough stages (proposal, not decided)

1. Terms + ADR (hub / worker device).
2. Worker installer: the same installer in "join" mode — Linux, then macOS,
   then Windows (Docker Desktop / WSL2).
3. Deploy an agent to a device: the node-agent starts/stops agent containers;
   "Runs on" field in the UI.
4. Move and outage: move an agent to another device; an offline device is
   shown clearly.
5. Hub in the cloud: VPS guide (HTTPS, backups); Mac/PC join as workers.

## Open questions for the operator

- Order: first connect the operator's own devices, or first "hub on a VPS" for
  other users?
- May workers belong to other people (team, friends), or only to the hub's
  owner? This changes the security requirements a lot.
