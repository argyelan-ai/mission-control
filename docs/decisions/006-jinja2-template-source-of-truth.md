# ADR-006 — Jinja2 Template as the Single Source of Truth for Agent Config

**Status:** Accepted
**Date:** 2025 (originally during the CLI-bridge setup)
**Scope:** Backend/Provisioning

_Translated from German 2026-12; content unchanged._

## Context

Every agent has several config files that have to exist on different systems:
- `SOUL.md` — system prompt (personality, role, rules)
- `TOOLS.md` — available API calls (filtered by scopes)
- `HEARTBEAT.md` — status protocol for the gateway
- `settings.json` — openclaude/claude Code config (enabledPlugins, model, systemPrompt)
- `agent.env` — environment variables (MC_AGENT_TOKEN, CLAUDE_CONFIG_DIR)
- `worker.sh` — host worker loop (legacy cli-bridge)
- `MEMORY.md` — knowledge-base template

These exist on the host (`~/.openclaw/agents/{slug}/`) AND in the Docker container (mounted). With every change to the agent configuration (scopes, skills, model, plugins, soul), several files have to be updated consistently.

Originally hardcoded, edited manually — quickly became inconsistent. Particularly problematic: scope changes had to be reflected manually in TOOLS.md (otherwise the agent had curl commands for endpoints it was not allowed to use).

## Decision

**All agent config files are rendered from Jinja2 templates.** The templates are the **single source of truth**, the output files are artifacts.

Templates live in `backend/templates/`:
- `SOUL.md.j2` — uses `role`, `agent_name`, `scopes`, `board_context`
- `HEARTBEAT.md.j2` — status protocol + curl examples
- `USER.md.j2` — persona of the operator (for agents)
- `MEMORY.md.j2` — memory structure
- `cli_agent_settings.json.j2` — openclaude/claude Code settings
- `cli_agent.env.j2` — env vars
- `cli_agent_worker.sh.j2` — worker.sh loop (legacy host)

**Rendering triggers:**
- `POST /agents` → `_provision_agent_background()` → render all templates
- `PATCH /agents/{id}/config` → `sync_agent_config_to_gateway()` renders + syncs via RPC
- `POST /agents/{id}/provision` → full reprovisioning
- `POST /agents/{id}/sync-config` → re-render selected files
- The CLI-bridge HTTP endpoint `/provision/{slug}` uses the same templates

**DB = input, templates = logic, files = output.** Direct file edits are overwritten on the next reprovision (see CLAUDE.md warning).

## Alternatives

- **A: Store config directly in the DB as JSON** → rejected because:
  - No git history for config changes
  - No code review for changes to the content (prompts, curl commands)
  - Hard to test (SQL snapshots instead of text diffs)
- **B: Python strings with f-format** → rejected because:
  - Poor readability for 200+ lines of Markdown
  - No syntax highlighting
  - Escaping hell with curl examples
- **C: Static files with placeholders** → rejected because scope filtering (TOOLS.md sections conditional) is not possible
- **D: Maintain CLI templates manually** → rejected because of drift between host and gateway

## Consequences

### Positive
- **Versionability**: templates in git, all changes traceable
- **Consistency**: one change → all agents consistent at the next reprovision
- **Scope filtering**: `{% if 'tasks:write' in scopes %}...{% endif %}` → only allowed sections in the output
- **Testable**: template rendering is unit-testable without a DB
- **Fallback**: if the gateway sync fails, local templates as a backup
- **Readability**: Markdown + Jinja2 is easy to read, can be reviewed by humans

### Negative
- **Indirection**: "Where do I change X?" — not directly in the file, but in the template
- **Reprovision duty**: after a template change, every agent has to be reprovisioned, otherwise the old version stays
- **Template drift**: if templates + DB fields diverge (new field in the model, template knows nothing about it), rendering breaks
- **Jinja2 sandbox**: no Python logic in the template, more complicated logic has to go into Python beforehand (context prep)
- **Whitespace problems**: Jinja2 `{%-` vs `{%` semantics are subtle, bugs have already been produced (see feedback_claude_binary_agent.md)

## References

- Templates: `backend/templates/*.j2`
- Renderer: `backend/app/services/template_renderer.py`
- CLI bridge uses: `scripts/cli-bridge.py:_provision_agent()` (loads `backend/templates/`)
- Warning: `CLAUDE.md` — `"Immer Template bearbeiten, nie direkt DB-PATCH"` (German; "Always edit the template, never PATCH the DB directly") <!-- lang-de-ok -->
- Related: ADR-009 (scope separation), feedback_claude_binary_agent.md, feedback_soul_md_api_calls.md
