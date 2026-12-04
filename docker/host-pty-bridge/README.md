# Host PTY Bridge

Mini WebSocket server (port 7682, 127.0.0.1) that attaches directly to the
Boss host tmux session. Counterpart to the docker-exec PTY pattern for
container agents. Replaces ttyd, because ttyd's frame protocol (command-byte
prefix) needed special wrapping in the backend.

## Architecture

```
Backend (Docker)
  ↓ ws://host.docker.internal:7682/
host-pty-bridge.py
  ↓ pty.openpty() + tmux attach
tmux -S ~/.mc/agents/boss-host/.tmux.sock boss-host:0
```

Wire format: raw bytes in both directions. Resize via JSON
`{"type":"resize","cols":N,"rows":N}` (matches the useAgentTerminal hook
format of the frontend).

## Install

```bash
# Prerequisite
python3 -c "import websockets" || pip3 install --user websockets

# Install + start the plist
cp docker/host-pty-bridge/com.openclaw.host-pty-bridge.plist ~/Library/LaunchAgents/
launchctl load -w ~/Library/LaunchAgents/com.openclaw.host-pty-bridge.plist

# Verify
launchctl list | grep openclaw.host-pty-bridge
lsof -iTCP:7682 -sTCP:LISTEN
```

## Stopping

```bash
launchctl unload ~/Library/LaunchAgents/com.openclaw.host-pty-bridge.plist
```

## Logs

`~/.mc/agents/boss-host/logs/host-pty-bridge.{out,err}`

## `?mode=keys` — keystrokes with acknowledgement (since 2026-09-05)

The sessions chat no longer sends Boss messages as raw bytes into a
pseudo-terminal, but like this:

```
ws://127.0.0.1:7682/?mode=keys[&session=…&socket=…]
→ {"type":"send_keys","keys":[{"literal":"text"},{"named":"Enter"}]}
← {"type":"ack","ok":true,"sent":2}            # or {"ok":false,"error":"…","sent":N}
```

For each entry the bridge runs `tmux -S <socket> send-keys -t <session> -l -- <text>`
or `send-keys <name>` (names: Escape, Enter, Up, Down, C-u — otherwise
`ok:false`) and only replies once tmux has returned. The backend counts only
`ok:true` as delivered; anything else becomes `502 boss_delivery_failed`.

**Why:** The pty path spawned `tmux attach` in a fresh pty per message,
wrote into it immediately and ended the client right after the last byte.
Bytes in the attach handshake or shortly before the kill were lost — depending
on load the Enter was missing (text sat unsent in the input field) or the whole
text, while the log reported "wrote 57 bytes". The pty mode remains for the
browser terminal (sessions page).

Tests: `python3 -m pytest docker/host-pty-bridge/tests -q`
