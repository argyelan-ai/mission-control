# Unsloth Studio on DGX Spark (or a comparable ARM64 host)

Unsloth Studio is the official web UI for inference + fine-tuning, based on [unslothai/unsloth](https://github.com/unslothai/unsloth). MC can drive the Studio as a fourth runtime type (start/stop via SSH + tmux, health via HTTP probe).

The official Unsloth Docker image is **amd64-only**. On a DGX Spark (aarch64) the native installer must be used.

## Prerequisites

- SSH access to the DGX as a user with a passwordless key (see `DGX_SSH_USER` in `.env`)
- Python ≥ 3.10 on the DGX
- Docker is available (other runtimes such as vLLM run there anyway)
- Host-side packages: `sudo apt-get install -y cmake build-essential libcurl4-openssl-dev pciutils`

## Installation

```bash
# On the DGX Spark
cd ~
git clone https://github.com/unslothai/unsloth.git unsloth-studio
cd unsloth-studio
./install.sh --local
```

The installer creates a Python virtualenv under `~/unsloth_studio` and installs PyTorch + Unsloth + Studio dependencies. Duration: 5–20 minutes depending on the network.

## Start (manually, for testing)

```bash
cd ~
~/unsloth_studio/bin/unsloth studio -H 0.0.0.0 -p 8888
```

The Studio is now reachable at `http://<dgx-ip>:8888`.

## Start (via MC)

1. Create the runtime (fresh installations have shipped no example runtimes since 2026-10):
   `POST /api/v1/runtimes/db` mit `slug: "unsloth-studio"`, `runtime_type: "unsloth"`,
   `endpoint: "http://<dgx-ip>:8888"`, `healthcheck_path: "/api/health"`, `enabled: true`.
   Existing installations already have the row (from the old seed) and only enable it.
2. The runtime appears in the UI under `/runtimes`.
3. To enable an existing, disabled row: PATCH via the UI (`PATCH /api/v1/runtimes/db/unsloth-studio` with `enabled: true`).
4. On the Runtimes page click **Start**. MC runs via SSH
   ```
   tmux new-session -d -s unsloth-studio 'cd ~ && unsloth studio -H 0.0.0.0 -p 8888'
   ```
   After 1–3 minutes the runtime goes to `ready`.

## Routing agents to Unsloth

Agent detail → runtime dropdown → choose `Unsloth Studio (DGX)` → **Apply & Restart**. On the next openclaude start the agent points to `http://<dgx-ip>:8888`.

> Note: Unsloth Studio must have a model loaded before agents can use it. This is done directly via the Unsloth Studio UI — not via MC. MC only controls the Studio lifecycle (start/stop), not which model is loaded.

## Troubleshooting

- **`tmux has-session` fails:** wrong SSH key? Test manually: `ssh <dgx-user>@<dgx> "tmux ls"`.
- **HTTP probe fails, state stays `warming`:** on first start Unsloth Studio needs a model download. Logs: `ssh <dgx-user>@<dgx> "tmux capture-pane -t unsloth-studio -p | tail -60"`.
- **Port 8888 in use:** another tool (often Jupyter) holds the port. Switch `runtimes.json` → `endpoint` + `startup-command` to a free port (e.g. 8889) and update the runtime row via `PATCH /api/v1/runtimes/db/unsloth-studio`.
- **Installer asks for sudo:** the `apt-get install` packages named in the prerequisites are missing. Install them once, then run `./install.sh --local` again.

## Removal

```bash
# On the DGX
tmux kill-session -t unsloth-studio 2>/dev/null
rm -rf ~/unsloth-studio ~/unsloth_studio
```

In MC: `DELETE /api/v1/runtimes/db/unsloth-studio`.
