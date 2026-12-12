# Agent Provisioning

> How an agent is created, provisioned on the gateway and configured.

## Overview

```
Template/Custom → DB Agent → Generate token → Gateway Provisioning → Config Sync → Ready for use
```

## 1. Agent Creation

### Via Template (user)
```
routers/agent_templates.py:instantiate_template()
  → POST /agent-templates/{template_id}/instantiate
  → _do_instantiate():
      → load template (soul_md, skills, role, model, emoji)
      → Agent INSERT (provision_status="local")
      → generate_agent_token() → PBKDF2-SHA256 Hash → agent_token_hash
      → token is returned once in the response (never visible again afterwards!)
      → _generate_tools_md(agent) → TOOLS.md with API endpoints
      → emit_event("agent.created")
```

### Via Specialized Templates
```
routers/agents.py:instantiate_specialized()
  → POST /agents/specialized/{spec_key}/instantiate
  → spec_key: planner, researcher, writer, reviewer
  → Finds matching builtin template → _do_instantiate()
```

### Via Agent (Board Lead)
```
routers/agent_scoped.py:agent_create_agent()
  → POST /agent/agents
  → Only the board lead may create agents
  → Explicit, non-empty scope list, never wider than the lead's own scopes
    (template route: the template's resolved list; 403 otherwise)
  → _do_instantiate() or custom creation
  → Optional: _provision_agent_background()
```

### Custom Agent
```
routers/agents.py:create_agent()
  → POST /agents
  → Agent INSERT with manual fields
  → generate_agent_token()
  → _generate_tools_md()
```

## 2. Token Generation

```python
# In routers/agents.py or agent_templates.py
raw_token = secrets.token_urlsafe(32)       # 256-bit random
salt = os.urandom(16)
hash = hashlib.pbkdf2_hmac("sha256", raw_token, salt, 200_000)
agent.agent_token_hash = f"{salt.hex()}:{hash.hex()}"
# raw_token is returned ONLY ONCE in the response
```

**Token Reset:**
```
routers/agents.py:reset_agent_token()
  → POST /agents/{agent_id}/reset-token
  → Generate new token, overwrite old hash
  → Return the new token once
```

## 3. Gateway Provisioning

```
routers/agents.py:provision_agent()
  → POST /agents/{agent_id}/provision
  → BackgroundTask: _provision_agent_background()
      → provision_status = "provisioning"
      → _cleanup_sync_ghosts() — delete orphaned sync entries
      → create gateway agent:
          → agents_update(gateway_agent_id, ...) OR new agent via RPC
          → set up workspace on the gateway
          → convert model format: _convert_model_to_oc_format()
      → write config files:
          → SOUL.md (identity + role)
          → TOOLS.md (API endpoints, generated via _generate_tools_md)
          → HEARTBEAT.md (heartbeat configuration)
      → provision_status = "provisioned"
      → provisioned_at = now()
      → emit_event("agent.provisioned")
```

## 4. Config Sync

### TOOLS.md Generation
```
_generate_tools_md(agent):
  → MC Backend URL (from settings)
  → Agent Token (Bearer Auth)
  → Available endpoints:
      - GET /agent/boards/{board_id} — board snapshot
      - POST/PATCH /agent/boards/{board_id}/tasks/* — task management
      - POST /agent/boards/{board_id}/memory — create memory
      - POST /agent/boards/{board_id}/approvals — request approval
      - POST /agent/boards/{board_id}/chat — chat message
      - GET/POST /agent/knowledge — knowledge base
      - POST /agent/content/{pipeline_id}/submit — submit content
```

### Config Update
```
routers/agents.py:update_agent_config()
  → PATCH /agents/{agent_id}/config/{file_type}
  → file_type: soul_md, tools_md, heartbeat_md, rules_md, identity_md
  → DB Update
  → Optional: sync_to_gateway=true
      → rpc.agents_files_set(gateway_agent_id, file_type, content)
```

### Bulk Config Sync
```
routers/agents.py:sync_agent_config()
  → POST /agents/{agent_id}/sync-config
  → Push all config files (soul_md, tools_md, heartbeat_md) to the gateway
```

## 5. Discord Integration

```
routers/agents.py:create_discord_channel()
  → POST /agents/{agent_id}/discord-channel
  → gateway_client.create_discord_channel(name, context, category_id)
  → Agent.discord_channel_id + discord_channel_name
  → gateway_client.bind_agent_channel(gateway_agent_id, channel_id)
```

## 6. Gateway Sync (reverse direction)

```
services/gateway_sync.py:sync_agents_from_gateway()
  → POST /gateways/openclaw/sync
  → Load all agents from the gateway (rpc.agents_list)
  → Matching logic:
      1. gateway_agent_id → direct mapping
      2. name fallback (only for agents without gateway_agent_id)
  → Sync direction:
      → OC → MC: model, status (gateway is master)
      → MC → OC: board_id, soul_md, tools_md (MC is master)
  → Duplicate handling: board-assigned agents preferred
```

## Provision-Status Flow

```
local → provisioning → provisioned
                    ↘ error
```

- `local`: agent exists only in the MC DB
- `provisioning`: background task is running
- `provisioned`: workspace + configs ready on the gateway
- `error`: provisioning failed

## Side-Effects

| Action | DB | Redis | Gateway | Discord |
|--------|----|----|---------|---------|
| Agent created | Agent + token | - | - | - |
| Provisioning | Agent UPDATE | - | Workspace + Files | - |
| Config Sync | Agent UPDATE | - | files_set() | - |
| Discord Channel | Agent UPDATE | - | bind_agent_channel() | Channel created |
| Gateway Sync | Agent UPDATE (bulk) | - | agents_list() | - |

## Edge Cases

- **Ghost Agents**: `_cleanup_sync_ghosts()` cleans up orphaned gateway sync entries
- **Model Format**: OpenClaw nutzt `provider/model-name`, MC sometimes stores it differently → `_convert_model_to_oc_format()`
- **Token security**: Token is visible only once; afterwards only the hash is stored. No recovery possible.
- **Duplicate during sync**: Board-assigned agents take precedence in the `by_gw_id` index
