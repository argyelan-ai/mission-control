<div align="center">

# Mission Control

**A phone remote for coding agents on your own models —
self-hosted, with approval gates.**

Ask your lead agent from the couch, watch every edit land as a live diff,
answer its questions with a tap — and keep the risky steps behind your
approval. Runs on your hardware, prefers your local models, AGPL —
with a **one-click model recipe for NVIDIA DGX Spark**.

[![CI](https://github.com/argyelan-ai/mission-control/actions/workflows/ci.yml/badge.svg)](https://github.com/argyelan-ai/mission-control/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/argyelan-ai/mission-control?labelColor=1c1c1c)](https://github.com/argyelan-ai/mission-control/releases)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-informational?labelColor=1c1c1c)](LICENSE)

[Spark recipe](#one-click-local-ai-on-dgx-spark) · [Install](#install) · [What it does](#what-it-does) · [Maturity](#what-is-stable-and-what-is-not) ·
[Docs](#docs) · [Roadmap](#where-its-going) · [Community](#community)

<img src="docs/assets/mc-hero.gif" width="100%" alt="Mission Control in 18 seconds: send a task from the phone, the agent asks and you tap, you approve the plan, it builds with live diffs — on your own models">

</div>

## One-click local AI on DGX Spark

Pick a recipe on the **Runtimes** page and click **Install** — the recipe
downloads the weights and sets up its engine while MC shows the live install
log. For two-box recipes MC picks a free second box and wires it in. One
click on **Start** switches a box (or a pair) to another recipe; a switch
lock refuses it while the engine is still serving requests.

<!-- recipes:start -->
| Recipe | Boxes | Engine | Measured on 2× DGX Spark |
|---|---|---|---|
| **GLM-5.3-Flash** · EXL3 4-bit · TensorFold | **2** (tensor parallel) | TensorFold | **62.6 tok/s** single stream · **211 tok/s** at 16 parallel · 1M context per request · prefill ~1,800 tok/s |
| **DeepSeek-V4.1-Flash-1214** · EXL3 2.9-bit · TensorFold | **2** (tensor parallel) | TensorFold | not yet measured by us |
<!-- recipes:end -->

These are the two recipes MC ships today; more recipes are on the way and land in
the same [catalog](backend/config/local-recipes.json). Both build on other people's engines, quants and
models — see [CREDITS](CREDITS.md). Note: the GLM recipe's default speculative
drafter is licensed CC BY-NC-ND 4.0 (non-commercial); a licence-free drafter
option exists. GLM numbers: our own benchmark (tokens counted from the
API's `usage`, greedy, 512-token answers, on our own 2× DGX Spark pair,
08 Oct 2026); the same weights on the plain vLLM recipe reach 34.6 tok/s —
the dedicated recipe is ~1.8× faster. The DeepSeek-V4.1-Flash-1214 recipe
(new, Dec 2026) is not yet measured by us; its upstream author publishes
~64 tok/s single stream and ~118 tok/s at 4 streams (upstream's numbers,
not ours). It reads images, and its install downloads ~420 GB and builds the
engine image locally (hours, once). **Catalog status:** `gb10_validated` is
`true` for both: GLM was installed from zero and started from the UI on
2× GB10; the DeepSeek recipe was switched to and from through MC on 2× GB10
and answered text and image requests (its install from zero through MC is not
yet proven); if you install one and hit a mismatch, open an issue with your
own numbers. How it works:
[ADR-077](docs/decisions/077-rezept-modell-ein-startbefehl.md)
· [Runtimes](docs/handbook/concepts/runtimes.md).

![Runtimes page: GPU boxes with the running model, context, speed, load and the Switch model button (demo data)](docs/assets/mc-runtimes.png)

## Why

Coding agents are good enough to work while you are away from the desk.
The tools around them are not:

- **You can't see what they do.** A terminal on another machine is no use on
  a phone. MC turns the agent's work into a chat you can read anywhere:
  every tool call, every edit as a diff, every file it touched.
- **You can't step in.** When an agent asks a question or wants approval, it
  waits — until you are back at a keyboard. In MC the question arrives as a
  card on your phone; you tap the answer and it carries on.
- **Your code and prompts go to someone else's cloud.** MC is self-hosted.
  Point the local agent at your own GPU box (vLLM, LM Studio, Ollama, any
  OpenAI-compatible `/v1`) and that work never leaves your network.
- **"Autonomous" usually means "unsupervised".** In MC, agents ask before
  risky actions — deploys, config changes, external posts — and your
  autonomy level decides whether that becomes a card you have to approve.
  MC also tells you exactly where the tokens went.

## What it does

MC is built around **two fixed agents** and one chat to steer them:

- a **lead agent** — your right hand, on Claude Code or on a local model;
- a **local omp agent** — small jobs on your own GPU box, driven over ACP.

### Watch every edit as it happens

Live tool output, a diff for each edit, file chips and the session cost —
in the chat, on phone and desktop. The **Changes panel** lists what this chat
changed, file by file, with **Revert**, **Commit** and **Open PR**.

![Desktop chat: the lead agent fixes a rounding bug; each edit shows as a diff and the Changes panel offers Revert, Commit and Open PR](docs/assets/mc-chat-desktop.png)

The commit message is suggested by your local model when one is set up
(otherwise MC writes a plain summary). The commit stays on your machine until
you open the PR.

![Commit dialog with a commit message suggested by the local model](docs/assets/mc-chat-commit.png)

### Answer questions and approve plans from your phone

<p align="center"><img src="docs/assets/mc-remote-phone.gif" width="260" alt="Phone: the operator taps an answer card, the local agent writes the file and the diff appears in the chat"></p>

The local omp agent can stop and ask. Its questions arrive as **question
cards**; in **plan mode** it writes a plan first and waits for *Approve*,
*Refine* or *Cancel*. Screenshots taken by browser tools show up right on
the tool card.

<p align="center">
  <img src="docs/assets/mc-phone-question.png" width="260" alt="Phone: the local agent asks two questions as tappable cards">
  <img src="docs/assets/mc-phone-plan.png" width="260" alt="Phone: plan approval card with Approve and execute, Refine plan, Cancel">
</p>

Phone use is **monitor and steer**: read, answer, approve, stop, send the
next instruction. Full editing stays at the desk. MC installs as a home
screen app (PWA manifest); it is not an offline app.

### Optional: talk to it

Call your lead agent from the chat and give instructions by voice. This uses
**OpenAI Realtime with your own API key** and has a **daily budget cap**
(default 5 USD). It is off by default (`VOICE_LIVE_ENABLED`) and in preview
([ADR-091](docs/decisions/091-live-voice-in-the-chat.md), still *Proposed*). On a phone the
browser only allows the microphone over HTTPS — see
[Reverse proxy & remote access](docs/handbook/operations/reverse-proxy.md#https-with-your-own-certificate).

### Optional: web search for your agents

Agents search the web with `mc search <words>` (or the MCP tool `web_search`)
through MC — title, url, snippet, sources cited. Start MC's own
[SearXNG](https://docs.searxng.org) engine with
`docker compose --profile search up -d searxng`, or point `SEARCH_URL` in
`.env` at a SearXNG you already run. Details:
[docs/setup/web-search.md](docs/setup/web-search.md).

## Local first, honestly

Your GPU boxes show up as runtimes with model, context, speed and load.
For each agent you choose the runtime yourself; heads (preview) pre-select a
local runtime when one exists. There is no automatic fallback from local to
cloud yet.


Not every coding tool runs on every model. The matrix shows what works
today — and says **no**, with the reason, where it doesn't:

![Harness × runtime matrix: which coding tool runs on which kind of model, including the pairs that do not work](docs/assets/harness-matrix.svg)

- **Claude Code runs on Claude.** It uses your own Claude Code login. Check
  your plan's terms for automated use.
- **Local models run through omp or OpenClaude.** Claude Code on a local
  model is not offered for agents.
- Switching an agent between runtimes goes through one switch service with a
  health check and rollback.

Details: [Runtimes](docs/handbook/concepts/runtimes.md) ·
[Run agents on a local LLM](docs/handbook/howto/local-llm.md).

## Guardrails

Agents ask MC before risky actions, and your settings decide what happens:

- **Autonomy levels per action.** For each kind of action you choose
  *Auto* (done), *Notify* (done, and you are told) or *Approve* (a card that
  waits for you). Deploys, config changes and external posts are set to
  *Approve* by default.
- **Approval cards.** An action set to *Approve* becomes a card in your inbox
  — one tap to allow or refuse, from the phone too.
- **Honest limit:** this gate works because the agent asks. MC does not yet
  block an agent that skips the question, and the local omp agent runs its
  own tools without per-call prompts. The enforced gates today are the ADR
  gate below and your Git host's branch protection.
- **ADR gate.** A pull request that changes a decision record cannot merge
  until you have approved that exact text. Editing it afterwards voids the
  approval.
- **Git, not magic.** Work lands on branches and pull requests. Merges use
  the GitHub CLI (`gh pr merge --squash`) and respect your branch protection
  and merge queue. There is no merge button in the phone chat.

![Settings → Autonomy: Auto, Notify or Approve for each action type](docs/assets/mc-autonomy.png)

## See where the tokens go

**Insights** shows tokens per day, the share that ran locally, where usage
comes from (lead agent, omp agents, heads, you) and the local share per
week. Costs are shown at list price, even on flat-rate plans, so you can
compare. The chat's context ring shows the prompt cache hit rate.

![Insights with demo data: tokens per day, the share that ran locally, usage by source and local share per week](docs/assets/mc-insights.png)

*The numbers in this picture are demo data.*

## What is stable and what is not

MC is changing direction ([ADR-102](docs/decisions/102-cockpit-direction.md)):
MC becomes the cockpit for your AI — one chat, your models and devices, your
knowledge — with chats instead of fixed agents and projects instead of the
task page. That is a plan, not built yet; the table shows what exists today.

| Status | What | How to get it |
|---|---|---|
| **Stable** | Core stack (boards, tasks, inbox, memory/vault, runtimes, insights, settings) · autonomy levels, approval cards, ADR gate · runtime switch with rollback | Default install |
| **New (Oct 2026), live** | Chat with live diffs and Changes panel (Revert / Commit / Open PR) · question cards and plan mode for omp agents · tool screenshots. In daily use; the phone acceptance check and reliability work are still open ([ROADMAP](docs/ROADMAP.md)) | Default install |
| **Preview, opt-in** | **Heads** — one short-lived coding session per job, in its own git worktree, ending in a PR and a run record | `HEADS_ENABLED=true` · **macOS host** (launchd + sandbox profile) |
| **Preview, opt-in** | **Night shift** — "run tonight" jobs and a morning report | `NIGHT_SHIFT_ENABLED=true` · needs heads, so **macOS host** |
| **Preview, opt-in** | **Live voice** in the chat ([ADR-091](docs/decisions/091-live-voice-in-the-chat.md)) | `VOICE_LIVE_ENABLED=true` + `OPENAI_API_KEY` · daily budget cap · HTTPS on the phone |
| **Frozen** | The persistent agent fleet (dispatch, healers, group chat) · Skill Lab, ClawHub and plugin management | Still in the code, no new work; being removed step by step ([ROADMAP](docs/ROADMAP.md) E5) |

**Fresh installs still start with the classic board.** The first-run wizard
offers a demo board with a small demo crew of agents and sample tasks. That
is the older picture of MC. The two-agent setup above is not created by the
wizard yet — the [quickstart](docs/handbook/howto/quickstart.md) walks you
through it.

![Home after the first run: the classic demo board with tasks in Inbox, In progress and Review](docs/assets/mc-home.png)

## Install

**You need:** git, curl, openssl and Docker with Compose v2. The installer
checks all of them at once and prints the exact command for anything that is
missing — it never installs system packages on its own.

```bash
# Debian / Ubuntu / Raspberry Pi OS
sudo apt update && sudo apt install -y git curl openssl
curl -fsSL https://get.docker.com | sh && sudo usermod -aG docker "$USER"   # then log out and in again
# macOS: install Docker Desktop (and git via Xcode tools or Homebrew)
```

Then:

```bash
curl -fsSL https://raw.githubusercontent.com/argyelan-ai/mission-control/main/install.sh | bash
```

![Installing Mission Control](docs/assets/install-demo.svg)

The installer installs the **latest release** — code and prebuilt images of
the same version (amd64 and arm64), so nothing has to be built. It writes
`.env` with fresh secrets, starts the stack and prints the address to open.
Developers who want `main` can pass `--channel edge` (built locally, not for
everyday use). Update an install later from its folder with
`curl -fsSL https://raw.githubusercontent.com/argyelan-ai/mission-control/main/install.sh | bash -s -- --update`
(never downgrades). Release rules: [ADR-092](docs/decisions/092-release-channels.md).

**On a server or a Pi without a screen** the installer notices and asks
whether you will open MC from another device. If yes, it creates the first
admin account right there in the terminal (password hidden) and only then
opens MC to your network — nobody else on the LAN can grab the admin account.
Flags: `--remote`, `--public-host <address>`, `--local`. Prefer to keep MC
private? Use an SSH tunnel (`ssh -L 8080:localhost:80 you@server`, then open
`http://localhost:8080`) or [Tailscale](https://tailscale.com)
(`tailscale serve --bg 80`, with `sudo` on Linux). Raspberry Pi notes (8 GB, SSD, memory cgroup):
[docs/setup/raspberry-pi.md](docs/setup/raspberry-pi.md).

On Linux, MC runs as your own user id (`PUID`/`PGID` in `.env`, set by the
installer). If `/health` reports `degraded`, the message says what to fix.
Run one-off commands as that user: `docker compose exec -u mcuser backend …`.

After the first login the **setup wizard** opens by itself and stays until
it is done. **After the install, no agent is running yet.** To get a lead
agent and a local omp agent you can steer from the chat, follow
**[Quickstart: install to your first remote-controlled agent](docs/handbook/howto/quickstart.md)**.

### Reach it from your phone

Keep MC off the public internet. The easiest way to your phone is
[Tailscale](https://tailscale.com): `tailscale serve --bg 80` (`sudo` on Linux) gives you an
HTTPS address inside your tailnet without opening MC to the LAN — HTTPS is
also what voice on the phone needs. Add MC to your home screen to use it as
an app. Other options (LAN address, your own reverse proxy):
[Reverse proxy & remote access](docs/handbook/operations/reverse-proxy.md).

## Platforms

| Platform | Path | Notes |
|---|---|---|
| **macOS** | the one-liner | Everything, including heads and night shift (preview) |
| **Linux server / NAS** | the one-liner | Core stack and Docker agents; no heads or host agents (they need macOS launchd) |
| **Windows 10/11** | `.\setup.ps1` — sets up WSL2 + Docker, then runs the installer ([guide](docs/setup/windows.md)) | Same as Linux |
| **Windows Server / company VM** | a small Linux VM next to your Windows VMs ([guide](docs/setup/windows.md#windows-server--company-hypervisors)) | Same as Linux |
| **Runtipi** | [community app store](https://github.com/argyelan-ai/tipi-store) | Core stack only |
| **Portainer** | [`deploy/catalogs/portainer-template.json`](deploy/catalogs/portainer-template.json) as an App Template source | Core stack only |
| **Umbrel / CasaOS** | manifests prepared in [`deploy/catalogs/`](deploy/catalogs/), not submitted | — |

Catalog installs run the core stack. Agents, heads and host-level extras
need the full install.

## How it fits together

![How Mission Control works: phone → MC with lead agent and local omp agent, approval gates and insights → local or cloud models → your repo, branch and pull request](docs/assets/how-it-works.svg)

- **Backend:** Python 3.12, FastAPI, SQLModel, PostgreSQL 16, Redis 7,
  Qdrant, Alembic, server-sent events.
- **Frontend:** Next.js 15 (App Router), TypeScript strict, Tailwind CSS v4,
  TanStack Query.
- **Infrastructure:** Docker Compose, Caddy. The backend reaches Docker only
  through a filtering socket proxy.

Full map and "where do I change what": [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Extending MC

MC is a slim core that grows through registries. Side panels, pages, Cmd-K
commands, settings sections and cards each have one registry, and the
built-in features are entries in it. Code from outside this repository is
not loaded yet. Where something can dock, and how far each place is:
[docs/extension-points.md](docs/extension-points.md) · the rules:
[ADR-107](docs/decisions/107-extension-points-and-building-blocks.md).

## Docs

| You want to… | Read |
|---|---|
| Find your way around `docs/` | [docs/README.md](docs/README.md) |
| Get from install to a remote-controlled agent | [Quickstart](docs/handbook/howto/quickstart.md) |
| Understand the lead agent, heads and the chat as remote control | [Heads and remote control](docs/handbook/concepts/heads-and-remote-control.md) |
| Look things up | [Handbook](docs/handbook/index.md) · [FAQ](docs/handbook/faq.md) |
| Connect GitHub | [docs/setup/github.md](docs/setup/github.md) |
| Update or back up | [Updating](docs/setup/updating.md) · [Backup & restore](docs/handbook/operations/backup-restore.md) |
| Add a panel, page, command or card | [Extension points](docs/extension-points.md) |
| Know why things are built this way | [PRINCIPLES](docs/PRINCIPLES.md) · [90 decision records](docs/decisions/) |

## Where it's going

No dates are promised; stages move when their acceptance check passes.
Six stages: write down the direction (in progress), the chat as home,
fewer pages with projects instead of tasks, models and devices in the core,
a real product (one-step install on Mac, Windows and NAS, update by button,
several users, modules), and an own phone app. Full status:
[docs/ROADMAP.md](docs/ROADMAP.md).

## Built in the open

- **90 decision records** in [`docs/decisions/`](docs/decisions/), each with
  its reason. Some are still *Proposed*; the status line says which.
- **10,000+ backend and 3,000+ frontend tests**, and a CI pipeline that
  boots a fresh install end to end.
- **Secure defaults:** ports bind to localhost until you opt in (the
  opt-in `voice` profile's LiveKit media ports are the exception),
  Docker only through a filtering socket proxy, secrets encrypted with
  Fernet. Reporting a vulnerability: [SECURITY.md](SECURITY.md).

Development:

```bash
cd backend && python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[test]" && pytest -q                  # backend
cd frontend-v2 && npm install && npm run test:run      # frontend
```

`make help` lists the common entry points. Rules for contributors and coding
agents: [CONTRIBUTING.md](CONTRIBUTING.md) · [AGENTS.md](AGENTS.md).

**Language note:** the repository language is English — code, comments,
docs and ADRs; the UI ships in English and, optionally, German. The project
grew in a German-speaking home lab, so some older ADRs and code comments are
still German; they are being translated ([docs/english-sweep.md](docs/english-sweep.md)).
New contributions are English only.

## Community

- **Questions & ideas** — [GitHub Discussions](https://github.com/argyelan-ai/mission-control/discussions)
- **Bugs** — [GitHub Issues](https://github.com/argyelan-ai/mission-control/issues)
- **Contributing** — [CONTRIBUTING.md](CONTRIBUTING.md)
- **Code of Conduct** — [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- **Security** — [SECURITY.md](SECURITY.md)

## Credits

Mission Control's DGX Spark recipe builds on GLM-5.3-Flash by Z.ai, the
EXL3 quantization format and ExLlamaV3 by turboderp, the TensorFold engine by
ashhart, the DFlash2 drafter by Inco AI and the recipe work of Mia's AI Lab.
MC drives the coding harnesses Claude Code, OpenClaude, omp, Hermes Agent,
Kimi Code and Grok Build. Full list with licences and links: [CREDITS.md](./CREDITS.md).

## License

AGPL-3.0 — see [LICENSE](LICENSE). Use it, self-host it, change it. If you
distribute a modified version or offer it as a network service, share your
changes under the same license. For commercial licensing beyond AGPL,
contact the maintainer.
