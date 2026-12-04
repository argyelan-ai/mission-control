# Gateway RPC (WebSocket)

> WebSocket-based communication between Mission Control and the OpenClaw Gateway.

## Overview

```
Mission Control ←WebSocket→ OpenClaw Gateway (Hetzner via Tailscale)
                   ↕
              Ed25519 Auth
              JSON-RPC 2.0
              Auto-Reconnect
```

**Singleton:** `services/openclaw_rpc.py` → `rpc = OpenClawRPC()`

## 1. WebSocket Setup & Handshake

```
rpc.connect():
  → open WebSocket to the Gateway WS URL
  → load device identity:
      ~/.openclaw/identity/device.json (device_id, device_name)
      ~/.openclaw/identity/device-auth.json (private_key Ed25519)
  → handshake sequence:
      1. Gateway sends challenge event: {"method": "connect", "params": {"challenge": "..."}}
      2. MC signs the challenge with the Ed25519 private key
      3. MC sends connect request: {"method": "connect", "params": {
           "deviceId": "...",
           "signature": "...",  // Ed25519 signature
           "version": "v2"
         }}
      4. Gateway sends connect response: {"result": {"authenticated": true}}
  → connected = True
  → start _receive_loop() (background task)
  → run state-change callbacks
```

## 2. Ed25519 Device Auth

```python
# Signature creation (v2):
payload = json.dumps({"challenge": challenge, "deviceId": device_id})
signature = private_key.sign(payload.encode())
# v1 fallback: sign only the challenge (without deviceId)
```

**Files:**
- `~/.openclaw/identity/device.json` — device_id, device_name
- `~/.openclaw/identity/device-auth.json` — Ed25519 Private Key (PEM)

## 3. Request/Response Pattern

```
rpc.request(method, params, timeout=30):
  → request_id = incrementing counter
  → create future → self._pending[request_id] = future
  → send JSON: {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
  → await future (with timeout)
  → Response: {"jsonrpc": "2.0", "id": request_id, "result": ...}
  → Or error: {"jsonrpc": "2.0", "id": request_id, "error": {"code": ..., "message": ...}}
```

## 4. Receive-Loop

```
_receive_loop():
  → endless loop: read WebSocket messages
  → parse JSON
  → IF "id" in message AND id in _pending:
      → resolve future with result/error
  → IF "method" in message (server push event):
      → event handler (e.g. state changes)
  → On WebSocket error/close:
      → connected = False
      → state-change callbacks (connected=False)
      → attempt auto-reconnect
```

## 5. Auto-Reconnect

```
On connection loss:
  → connected = False
  → Callbacks: on_state_change(connected=False)
  → Watchdog detects the RPC disconnect (_on_rpc_state_change)
  → emit_event("gateway.disconnected", severity="warning")
  → Next watchdog cycle (30s): try rpc.connect()
  → On success: emit_event("gateway.connected")
```

## 6. Available RPC Methods

### Core
| Method | RPC Method | Timeout | Description |
|---------|-----------|---------|-------------|
| `health()` | `health` | 10s | Gateway health check |
| `agents_list()` | `agents.list` | 15s | All agents |
| `agents_get(id)` | `agents.get` | 10s | Agent details |
| `agents_update(id, **kw)` | `agents.update` | 15s | Update agent |
| `models_list()` | `models.list` | 15s | Available AI models |

### Chat & Sessions
| Method | RPC Method | Timeout | Description |
|---------|-----------|---------|-------------|
| `chat_send(agent_id, msg)` | `chat.send` | 60s | Message to agent (finds session) |
| `chat_history(key, limit)` | `chat.history` | 15s | Chat history of a session |
| `sessions_list(limit)` | `sessions.list` | 15s | Active sessions |
| `sessions_reset(key)` | `sessions.reset` | 15s | Reset session |
| `sessions_history(key, limit)` | `sessions.history` | 15s | Session history |

### Config
| Method | RPC Method | Timeout | Description |
|---------|-----------|---------|-------------|
| `config_get(keys)` | `config.get` | 10s | Read gateway config |
| `config_patch(patch)` | `config.patch` | 15s | Change config (optimistic concurrency) |

### Files
| Method | RPC Method | Timeout | Description |
|---------|-----------|---------|-------------|
| `agents_files_get(id, type)` | `agents.files.get` | 10s | Read agent file |
| `agents_files_set(id, type, content)` | `agents.files.set` | 15s | Write agent file |

### Skills
| Method | RPC Method | Timeout | Description |
|---------|-----------|---------|-------------|
| `skills_status(agent_id)` | `skills.status` | 15s | Skill status of an agent |
| `skills_bins()` | `skills.bins` | 15s | Available skill binaries |
| `skills_install(name, id, timeout)` | `skills.install` | 120s | Install skill |
| `skills_update(key, enabled, ...)` | `skills.update` | 15s | Configure skill |

### Polling
```
poll_agent_reply(gateway_agent_id, max_attempts=15, interval=2):
  → Loop: load chat_history
  → Last message = assistant?
      → YES: extract text parts (ignore thinking)
      → strip OpenClaw-internal tags (<oc-...>)
      → return cleaned text
  → max_attempts reached? → return None
```

## Session-Key Pattern

```
Session keys in the gateway:
  "agent:{gateway_agent_id}:main"    — main session
  "agent:{gateway_agent_id}"         — fallback pattern

chat_send() looks for an active session:
  → load sessions_list()
  → Match: session.agentId == gateway_agent_id
  → No match? → RPCError("No active session")
```

## Who uses RPC?

| Caller | Methods | Purpose |
|--------|----------|-------|
| `dispatch.py` | `chat_send()` | Task messages to agents |
| `watchdog.py` | `sessions_list()`, `chat_send()` | Health checks, phase notifications, queue processing |
| `task_runner.py` | `chat_send()` | Task reminders and escalation |
| `gateway.py` (Router) | All | Frontend proxy to gateway |
| `planner.py` | `chat_send()`, `poll_agent_reply()` | Planner chat |
| `research.py` | `chat_send()`, `poll_agent_reply()` | Research chat |
| `chat.py` | `chat_send()`, `poll_agent_reply()`, `sessions_history()` | Agent DMs |
| `agents.py` | `agents_files_set()`, `agents_update()` | Provisioning + config sync |
| `skills.py` | `skills_*()` | Skill management |
| `models.py` | `models_list()` | Model catalog |
| `gateway_sync.py` | `agents_list()`, `config_get()` | Agent sync |

## Edge Cases

- **v1/v2 Auth**: Both signature versions are tried (v2 first, v1 fallback)
- **Timeout Handling**: Each method has its own timeout; pending futures are cleaned up
- **Idempotency**: `chat_send()` generates a UUID as idempotency key
- **Connection State**: `connected` property, callbacks via `on_state_change()`
- **Concurrent Requests**: Multiple requests at the same time are possible (request ID mapping)
