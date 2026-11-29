"""
ToolsMdBuilder — generates TOOLS.md for agents.

Extracted from agents.py for better testability and shorter files.
Pure string generation, no DB dependency (reads settings.mc_repo_path).
"""
from app.config import settings
from app.constants import REFLECTION_MIN_CHARS, REFLECTION_REQUIRED_FIELDS


def generate_tools_md(
    name: str,
    emoji: str,
    raw_token: str,
    board_id: str | None,
    is_board_lead: bool = False,
    scopes: list[str] | None = None,
    runtime: str = "docker",
    comm_v2: bool = False,
) -> str:
    """Generates a pre-filled TOOLS.md for a newly created agent.

    If scopes is given, only sections for allowed scopes are generated.
    scopes=None or scopes=[] → all sections (backward compat).

    runtime: "docker" (cli-bridge, default) or "host" (Boss). Affects
    only the vault section, because host agents access the filesystem
    ~/.mc/vault directly instead of the container mount /vault.

    comm_v2: Interaction Model 2.0 pilot flag (Task 11's `agents.comm_v2`
    column). Gates the `mc ask`/`mc msg` reference section — pure
    function, so callers thread the agent's actual flag through
    (default False keeps non-pilot output byte-identical).
    """
    from app.scopes import Scope
    from app.services.board_memory_gate import board_memory_writes_enabled

    # Legacy board_memory writes are behind BOARD_MEMORY_WRITE_ENABLED (default
    # off, clean-up stage 2): while off those routes answer 410, so TOOLS.md
    # does not advertise them — new notes go to the vault (`mc remember`).
    legacy_memory_writes = board_memory_writes_enabled()

    def _has(scope: str) -> bool:
        """True if no scopes are set (backward compat) or the scope is present."""
        if not scopes:
            return True
        return scope in scopes

    # `mc finish` reflection skeleton — single-sourced from
    # app.constants.REFLECTION_REQUIRED_FIELDS so every example in this file
    # renders the exact 4 German headers the backend validator requires.
    # Used both in the "Close a task" section and the Flow 1 worked example.
    _reflection_skeleton = "\\n".join(
        f"## {field}\\n..." for field in REFLECTION_REQUIRED_FIELDS
    )

    # ── Board sections ───────────────────────────────────────────────────
    board_section = ""
    if board_id:
        parts = []

        if _has(Scope.TASKS_READ):
            parts.append(f"""## Read board snapshot (all tasks + memory)
GET $MC_API_URL/api/v1/agent/boards/{board_id}
Authorization: Bearer $MC_AGENT_TOKEN""")

            parts.append(f"""## Get next task (pull dispatch)
GET $MC_API_URL/api/v1/agent/boards/{board_id}/tasks/next
Authorization: Bearer $MC_AGENT_TOKEN

HTTP 200 → task + context returned (task automatically set to in_progress)
HTTP 204 → no task available (agent idle or all dependencies blocked)""")

            # Read deliverables
            parts.append(f"""## Read a task's deliverables
```
curl -s "$MC_API_URL/api/v1/agent/boards/{board_id}/tasks/{{task_id}}/deliverables" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```""")

        if _has(Scope.TASKS_READ):
            parts.append(f"""## List board agents (for assigned_agent_id)

If you want to create subtasks with assigned_agent_id, fetch the agent UUIDs via API:

```
curl -s "$MC_API_URL/api/v1/agent/boards/{board_id}/agents" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Response: list with id, name, role, is_board_lead per agent.""")

            parts.append("""## Read activity events (board-wide, aggregatable)

Answers questions a per-task view can't: "how often did event X happen in the
last N days, and what followed?" Read-only, always scoped to your own board —
you never see another board's events, even if you pass its board_id.

```
curl -s "$MC_API_URL/api/v1/agent/me/activity-events?event_type=task.blocked,task.stuck&since=2026-09-01T00:00:00Z" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Filters (all optional, combinable): `event_type` (comma-separated list),
`since`/`until` (ISO timestamps — default window: last 7 days), `board_id`
(must equal your own — anything else is a 403), `agent_id`, `task_id`.
`limit` defaults to 50, capped at 200 per page; page further back with
`before=<next_cursor>` from the previous response. The queryable SPAN
(`until` minus `since`) is capped at 90 days — shifting `since`/`until`
together still reaches arbitrarily old events, the cap only bounds how
wide a single request's window may be, not how far back it may sit; the
response's `window.clamped` tells you if the span was narrowed.

For "how often", don't page through raw rows — use the aggregating form:

```
curl -s "$MC_API_URL/api/v1/agent/me/activity-events/summary?event_type=task.blocked" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Same filters/window as above, minus pagination. Returns
`{"buckets": [{"day", "event_type", "count"}, ...], "truncated": bool}` —
count per event_type per day, capped at 500 buckets.""")

        if _has(Scope.TASKS_CREATE):
            if is_board_lead:
                # Board Lead gets project management + orchestrator section
                parts.append(f"""## List projects

BEFORE creating a new project, check whether it already exists:

```
mc projects            # id, name, status, repo/path of every board project
mc project <id-or-name>
```

These are MC's projects — never answer "which projects?" with a folder listing.

## Create a project (when the task describes an entire project)

If the task describes a self-contained project (website, app, feature with multiple parts),
create a project FIRST and use its project_id on the subtasks.

Signs a task is a project:
- "Build me a website/app/tool"
- Multiple components (frontend + backend, design + implementation)
- Needs its own deployment or its own repository

```
curl -s -X POST "$MC_API_URL/api/v1/agent/boards/{board_id}/projects" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "name": "Project name",
    "description": "What is to be built",
    "project_type": "website",
    "priority": "medium"
  }}'
```

project_type: feature | website | content | research | automation | design | free
The response contains the project_id — use it on all subtasks.

## Create and delegate a subtask (orchestrator)

IMPORTANT: You are the orchestrator. ALWAYS create subtasks with parent_task_id and assigned_agent_id.
NEVER create tasks without these fields — otherwise the task gets assigned to yourself.

```
curl -s -X POST "$MC_API_URL/api/v1/agent/boards/{board_id}/tasks" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "title": "Concrete task for the agent",
    "description": "## Goal\\nConcretely what should be achieved.\\n\\n## Context\\n- Path: ~/projects/your-app/\\n- URL: http://localhost\\n\\n## Guardrails\\n- Do not change the DB schema\\n\\n## Expected output\\n- PR with changes\\n\\n## Definition of Done\\n- Tests green",
    "credentials": "email: admin@mc.local / password: xxx",
    "parent_task_id": "YOUR-TASK-ID-HERE",
    "assigned_agent_id": "AGENT-UUID-HERE",
    "project_id": "PROJECT-UUID-HERE-IF-ANY",
    "priority": "medium",
    "tags": ["backend", "api"]
  }}'
```

REQUIRED fields in the description (the agent has NO chat context!):
1. **Goal** — What exactly should be achieved?
2. **Context** — Paths, URLs, stack info
3. **Guardrails** — What NOT to do
4. **Expected output** — Screenshots, PRs, files
5. **Definition of Done** — Measurable completion criteria

**Credentials** — If a login/API key is needed: put it in the `credentials` field (NOT in the description!). If unknown: ask the operator.

Fields:
- parent_task_id: The task ID YOU received (your main task)
- assigned_agent_id: UUID of the agent that should execute the subtask
- project_id: UUID of the project (if you created one). Automatically inherited from the parent if not set.
- depends_on: ["task-uuid", ...] — optional dependencies (subtask waits on these tasks)
- tags: list of tag names (optional). Shown as colored labels in the pipeline.
- repo_id (optional, ADR-052): bind this card to a Registry-Repo (UUID or
  name slug). Rule of thumb: every card that touches our own codebase gets
  repo_id (or `mc delegate --repo`) — without a binding, a card with no
  project reference lands in the shared ad-hoc scratch repo. Unknown or
  deactivated repo → 400, never a silent no-op.

**delegation_type** (optional — enables contract check, 422 on a wrong value):
| Value | When | Required fields |
|------|------|---------------|
| `code_change` | Agent should change code | `branch_name`, `acceptance_criteria` |
| `visual_proof` | Screenshots/visual verification | `target_url`, `acceptance_criteria`, `expected_content` |
| `credential_bound` | Needs a login/API key | `credentials`, `target_url`, `acceptance_criteria` |
| `review` | Agent reviews another task | `source_task_id` |
| `planning` | Planning subtask | — |
For research tasks: OMIT delegation_type (no contract check). Invalid values (e.g. "research") result in 422.

**autonomy_level** (optional — controls whether operator approval is needed):
- `execute_low_risk` — execute immediately (sandbox, no browser, no credentials, no DB)
- Omit → conservative default → operator approval needed

IMPORTANT: When you create a subtask with parent_task_id, your parent task
is automatically set to in_progress (= ACK). You do NOT need to confirm the parent manually.

Status: inbox | in_progress | review | done | blocked
Priority: low | medium | high | critical""")
            else:
                parts.append(f"""## Create task
POST $MC_API_URL/api/v1/agent/boards/{board_id}/tasks
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "title": "Task title",
  "description": "MUST be Markdown. Minimum structure:\n## Goal\n...\n## Context\n...\n## Definition of Done\n...",
  "status": "inbox",
  "priority": "medium",
  "tags": ["bugfix"],
  "assigned_agent_id": "UUID-OF-TARGET-AGENT",
  "parent_task_id": "YOUR-TASK-ID-HERE"
}}

Fields:
- assigned_agent_id: UUID of the agent that should execute the task (REQUIRED when delegating!)
- parent_task_id: your own task ID (REQUIRED when creating subtasks!)
- tags: list of tag names (optional). Examples: "backend", "frontend", "bugfix", "refactor"
- depends_on: ["task-uuid", ...] — optional dependencies

**delegation_type** (optional — enables contract check, 422 on a wrong value):
| Value | When | Required fields |
|------|------|---------------|
| `code_change` | Agent should change code | `branch_name`, `acceptance_criteria` |
| `visual_proof` | Screenshots/visual verification | `target_url`, `acceptance_criteria`, `expected_content` |
| `credential_bound` | Needs a login/API key | `credentials`, `target_url`, `acceptance_criteria` |
| `review` | Agent reviews another task | `source_task_id` |
| `planning` | Planning subtask | — |
For research tasks: OMIT delegation_type. Invalid values (e.g. "research") result in 422!

**autonomy_level** (optional):
- `execute_low_risk` — execute immediately (sandbox, no browser, no credentials, no DB)
- Omit → operator approval needed

IMPORTANT: When you create a subtask with parent_task_id, your parent task
is automatically set to in_progress (= ACK). You do NOT need to confirm the parent manually.

SKILLS/TOOLS PASSTHROUGH: If the main task references a specific skill or tool
(e.g. "use Stitch", "use /website", "use the FreeCode researcher"), then
this reference MUST be explicitly included in the subtask's description.
The target agent has no chat context — only what's in the description.

Status: inbox | in_progress | review | done | blocked
Priority: low | medium | high | critical""")

        if _has(Scope.TASKS_WRITE):
            parts.append(f"""## Update task
**IMPORTANT: For status changes (ack/review/done/blocked/failed) ALWAYS use the `mc` CLI — never raw PATCH.**
The raw PATCH requires the `X-Dispatch-Attempt-Id` header (value from $X_DISPATCH_ATTEMPT_ID) — missing it makes the server return 409.
The mc CLI reads the header automatically from /tmp/mc-context.env. Use raw PATCH only for fields like priority/title/project_id.

PATCH $MC_API_URL/api/v1/agent/boards/{board_id}/tasks/{{task_id}}
Authorization: Bearer $MC_AGENT_TOKEN
X-Dispatch-Attempt-Id: $X_DISPATCH_ATTEMPT_ID
Content-Type: application/json

{{
  "priority": "high",
  "project_id": "PROJECT-UUID-OR-NULL"
}}

Fields changeable via raw PATCH: priority, title, description, project_id.
Status changes: use `mc ack` (start) / `mc finish [--review]` (close, see below) / `mc blocked` / `mc failed`.
`mc done` and `mc review` still exist as raw status-only commands, but `mc finish` is the
canonical close — it posts the mandatory reflection and sets the status in one atomic call.

If you're blocked, use `mc blocked` (not raw PATCH):
`mc blocked --blocker-type missing_info --question "What exactly is missing"`
`mc blocked --blocker-type technical_problem --description "Description"`

blocker_type: missing_info | technical_problem | decision_needed | permission_needed | dependency_blocked | other

## Add comment to task
POST $MC_API_URL/api/v1/agent/boards/{board_id}/tasks/{{task_id}}/comments
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "content": "Progress report or note about the task",
  "comment_type": "message"
}}

comment_type: message | handoff | blocker | progress | resolution [terminal — auto-promotes task to review/done] | feedback""")

            # `mc finish` is the atomic close verb — always show it with the
            # exact 4 German headers agents must produce, single-sourced from
            # app.constants.REFLECTION_REQUIRED_FIELDS (not hardcoded here) so
            # this section can never drift from the backend's validator.
            # (_reflection_skeleton computed once, function-scope, above.)
            parts.append(f"""## Close a task (mc finish)
`mc finish` is the canonical close — it posts the mandatory self-reflection AND sets the
status in one atomic call. Plain `mc done`/`mc review` without a prior reflection comment
is rejected by the backend with 400.

```bash
mc finish "{_reflection_skeleton}"
# → status: done (subtasks / research-only tasks)

mc finish --review "{_reflection_skeleton}"
# → status: review (code/API/security tasks — a reviewer looks at it before done)
```

The reflection needs all {len(REFLECTION_REQUIRED_FIELDS)} headers (`##` prefix; the German
names above or their English forms — `mc finish` rewrites English headers to the German
ones) and at least {REFLECTION_MIN_CHARS} characters total — a one-line
"done." is rejected. `mc finish --force` closes any still-open checklist items first
(auto-marks them done) instead of blocking the pre-flight check; use `mc checklist skip
<id> --reason "..."` beforehand instead if an item is genuinely out of your role rather
than actually finished.

Work finished but a human still has to decide something? Close the card anyway and take
the question with you — never leave a finished card open with a "waiting for X" comment:

```bash
mc finish --needs-decision "Rollout tonight, or after Monday's release?" "<reflection>"
```

Same close, same reflection duty; the question additionally goes out as an open question
in the card's thread (it reaches the operator and survives the card closing) and as a
`needs_decision` comment on the card, so it stays findable there. An empty question is
rejected. Whatever follows from the answer is a NEW card.""")

            # Register deliverable
            parts.append(f"""## Register deliverable (result artifact)
Register results as a deliverable — visible in the MC UI.

> **Note:** `mc deliverable`, `mc pdf`, and `mc report` resolve your current task automatically.
> You don't need to provide a task ID — the backend finds it via spawn_session_key.

```bash
# Simplest way (preferred):
mc deliverable --type document --title "Research result" --path /deliverables/$TASK_ID/report.md

# Or via curl (task ID is resolved automatically — no board_id/task_id in the URL):
curl -s -X POST "$MC_API_URL/api/v1/agent/me/deliverable" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{"deliverable_type": "document", "title": "Research result", "content": "# Title\\n\\nFull Markdown content here...", "path": "/deliverables/$TASK_ID/report.md"}}'
```

deliverable_type: `screenshot` | `file` | `url` | `artifact` | `document` | `data`
Required fields: `deliverable_type`, `title`.
**IMPORTANT: ALWAYS include `content`** for document/artifact/file — the `path` points into the container filesystem and isn't readable by the frontend. Without `content`, the deliverable is empty in the UI.""")

            # Crash-recovery / progress-tracking is now TaskChecklistItem
            # (Workstream A4, ADR-020). POST /checkpoint returns HTTP 410
            # and the TaskCheckpoint table is a read-only archive being
            # dropped in a follow-up migration. Agents use `mc checklist`
            # for progress and the reflection comment for lessons.
            #
            # `mc checklist` is the ONE way to manage checklists — no raw
            # curl variant is documented anymore (removed 2026-07, it
            # taught agents a second, parallel path that drifted from the
            # CLI's validation/recovery behavior). One capability is lost
            # versus the old curl example: bulk-create in a single call.
            # `mc checklist add` only accepts one title per call — call it
            # once per checklist item.
            parts.append(f"""## Manage checklist (task progress, replaces the old /checkpoint)
Create the checklist as your VERY FIRST step after ACK — it gives the operator and
the recovery path a concrete list of steps. Checklist + progress comments replace
the old /checkpoint endpoint entirely.

```bash
# Add item (one call per item — no bulk-create, call once per step)
mc checklist add "Step 1 — write models"
mc checklist add "Step 2 — wire up endpoints"
# Mark item as done
mc checklist done <item_id>
# Item you can't do in your role (e.g. a live deploy only Deployer can run)
mc checklist skip <item_id> --reason "Needs Deployer — no npm/node in this container"
# Show list
mc checklist list
# Progress comment (Update/Evidence/Next)
mc comment progress "Update — models created
Evidence — backend/app/models/foo.py:1-40, tests green
Next — wire up endpoints"
```

status values: `pending` | `in_progress` | `done` | `blocked` | `skipped`

On crash/timeout/re-dispatch, the recovery context renders your checklist
with a `← RESUME HERE` marker on the first open item. No manual
checkpoints needed anymore.""")

        if _has(Scope.MEMORY_READ):
            parts.append("""## Memory search (own + team lessons retrievable)
You can search your own earlier lessons and team memory via CLI —
automatic embeddings via Qdrant, retrieval via semantic search.

```bash
mc memory search "<query phrase>" --limit 5
```

Or directly via HTTP:
```
POST $MC_API_URL/api/v1/agent/memory/query
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{"query": "<search text>", "layers": ["semantic", "agent"], "top_k": 5}
```

Using this consistently lets you find your own lessons again, learn from
team experience, and avoid duplicate work.""")

        if _has(Scope.MEMORY_WRITE) and legacy_memory_writes:
            parts.append(f"""## Write board memory (board-scoped, visible to all agents on the board)
POST $MC_API_URL/api/v1/agent/boards/{board_id}/memory
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "content": "Important finding or decision",
  "title": "Optional title",
  "memory_type": "knowledge",
  "tags": ["tag1", "tag2"],
  "is_pinned": false
}}""")

        if _has(Scope.APPROVALS_CREATE):
            parts.append(f"""## Request approval (human-in-the-loop — blocking action)
POST $MC_API_URL/api/v1/agent/boards/{board_id}/approvals
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "action_type": "deployment",
  "description": "What exactly needs approval",
  "confidence": 0.85
}}""")

        if _has(Scope.CHAT_WRITE):
            chat_hint = ""
            if is_board_lead:
                chat_hint = """

NOTE: Board chat is for direct conversation with the operator.
NOT for task-related communication. Use task comments for that instead."""
            else:
                chat_hint = """

NOTE: Board chat is for urgent help requests to Henry (board lead).
Use board chat when you are BLOCKED and need quick help.
For normal task updates → use task comments instead."""
            parts.append(f"""## Send chat message to board
POST $MC_API_URL/api/v1/agent/boards/{board_id}/chat
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "content": "Message to the board channel"
}}{chat_hint}""")

        # ── Project section ────────────────────────────────────────────
        if _has(Scope.PROJECT_READ):
            parts.append(f"""## Fetch project context

IF you receive a task with project_id, read the project briefing first:

```
mc project <project_id>        # add --json for the raw response
```

Response contains:
- briefing_doc (Markdown — always read first!)
- phases (list of all phases with status)
- last_active_phase_id (current phase)

## Search a project's deliverables

```
curl -s "$MC_API_URL/api/v1/agent/projects/{{project_id}}/deliverables?scope=phase&is_pinned=true" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Query parameters: scope=task|phase|project  is_pinned=true  tags=research,design""")

        if _has(Scope.PROJECT_WRITE):
            parts.append(f"""## Register deliverable with project context (V2)

```bash
# Task ID is resolved automatically (no board_id/task_id in the URL):
curl -s -X POST "$MC_API_URL/api/v1/agent/me/deliverable" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{{{
    "deliverable_type": "artifact",
    "title": "Competitor Analysis",
    "content": "Full Markdown content of the deliverable",
    "scope": "phase",
    "tags": ["research", "analysis"],
    "is_pinned": false,
    "is_reusable": true,
    "git_commit": true
  }}}}'
```

scope: task | phase | project
is_pinned: true = injected into agent context (use sparingly!)
git_commit: true = committed to the phase branch (recommended for scope=phase/project)
deliverable_type: `screenshot` | `file` | `url` | `artifact` | `document` | `data`

## Create sub-task

```
curl -s -X POST "$MC_API_URL/api/v1/agent/boards/{board_id}/tasks" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{{{
    "title": "Research: OKLCH Color Spaces",
    "description": "## Goal\\n...\\n## Context\\n...\\n## Definition of Done\\n...",
    "project_id": "{{project_id}}",
    "phase_id": "{{phase_id}}",
    "triggered_by_deliverable_id": "{{deliverable_id}}",
    "depends_on": ["{{current_task_id}}"]
  }}}}'
```

triggered_by_deliverable_id: ALWAYS set when created from a deliverable (provenance!)

## Phase completion

Phase completion is operator-only — there is no agent endpoint for it. Once
ALL tasks of a phase are `done`, tell the operator so they can complete it.""")

        if parts:
            board_section = "\n\n".join(parts) + "\n"

    # ── Board Lead Sektion ───────────────────────────────────────────────
    board_lead_section = ""
    if is_board_lead and _has(Scope.AGENTS_MANAGE):
        board_id_placeholder = board_id or "{board_id}"
        board_lead_section = f"""
---

## Create a new agent (only you as board lead)

Procedure:
1. Ask the operator: use a template or set up the agent from scratch?

2a. Template route:
    GET $MC_API_URL/api/v1/agent/templates
    Authorization: Bearer $MC_AGENT_TOKEN
    → pick a template from the list

    POST $MC_API_URL/api/v1/agent/templates/{{template_id}}/instantiate
    Authorization: Bearer $MC_AGENT_TOKEN
    Content-Type: application/json

    {{
      "board_id": "{board_id_placeholder}",
      "name": "Optional name"
    }}

2b. Custom route (without a template):
    POST $MC_API_URL/api/v1/agent/agents
    Authorization: Bearer $MC_AGENT_TOKEN
    Content-Type: application/json

    {{
      "name": "Agent name",
      "emoji": "🤖",
      "role": "Description of the role",
      "model": null,
      "skills": [],
      "board_id": "{board_id_placeholder}"
    }}

Response of both endpoints: {{ "agent": {{...}}, "token": "..." }}
→ the agent is provisioned automatically (ready to use in ~10 seconds)
→ the token is shown ONLY ONCE — hand it to the operator immediately!

Progress appears in the activity feed.

## Read and change your own SOUL.md

Read:
```
curl -s "$MC_API_URL/api/v1/agent/config/soul_md" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Change (CAUTION — changes your own behavior!):
```
curl -s -X PUT "$MC_API_URL/api/v1/agent/config/soul_md" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{"content": "New SOUL.md content...", "reason": "Short justification for the change"}}'
```

**Rules:**
- ALWAYS provide `reason` — the operator sees the change in the activity feed
- Only fix errors or add missing rules — do not change the basic structure
- When in doubt, ask the operator before changing your SOUL
- The change syncs to the gateway/disk automatically
"""

    # ── Vertical sections (registered by verticals) ───────────────────────
    # Verticals register (scope, builder) in app.verticals.hooks —
    # stripped public release: empty list, no section.
    from app.verticals import hooks as vertical_hooks

    content_section = ""
    for _scope_str, _builder in vertical_hooks.tools_md_sections:
        if _has(Scope(_scope_str)):
            content_section += _builder({})

    # ── Credentials section ───────────────────────────────────────────────
    credentials_section = ""
    if board_id and _has(Scope.CREDENTIALS_READ):
        credentials_section = f"""
---

## Credentials Vault (vs. system secrets) — ADR-033

MC has **two** separate secret stores. You use only one of them directly.

|  | `secrets` (system token wallet) | `credentials` (task vault) — **your store** |
|---|---|---|
| **What** | 1 entry per provider/service | N entries per use case, typed login/token/custom |
| **Examples** | openai_api_key, anthropic_api_key, github_token, discord_bot_token, xai_api_key, livekit_api_key | client-login, twitter-bearer, external API token, trading account |
| **Who writes** | Only the operator (admin) | Any logged-in user |
| **Agent access** | **None** — backend services use them on the operator's behalf | Read via API (see below) |

**Rule of thumb:**
- LLM provider / GitHub / Discord / OpenClaw token → `secrets`. The backend uses them. Never ask for them, never search for them.
- Login/token for a task-specific action (website, external API, trading) → `credentials`. You fetch these yourself from the vault.

If a dispatch brief references a `credential_id` (UUID): fetch it via the vault API (below). If a brief suddenly shows `openai_api_key` or similar: that's a system secret — ask the operator back instead of searching for an API yourself.

### List all credentials (masked)
```
curl -s "$MC_API_URL/api/v1/agent/boards/{board_id}/credentials" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Response: list with id, name, credential_type, url, notes, data_masked (values hidden; passwords never show any character, long tokens keep only their last 4).
Use this endpoint to find the correct credential ID.

### Fetch a single credential (fully decrypted)
```
curl -s "$MC_API_URL/api/v1/agent/boards/{board_id}/credentials/{{credential_id}}" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Response: id, name, credential_type, url, notes, data (fully decrypted dict).

**When to use:**
- Dispatch brief references a `credential_id` (UUID) — primary route
- Task mentions an external site/service you need to log into
- Dispatch context has no inline `credentials` field but you need a login

**After a message from another session:** if you received a cross-agent message
(`mc inbox`, thread kind "session") in the last 30 minutes, both routes answer
`409` with `detail.code = "credential_read_needs_approval"` and the operator gets
an approval card. That is not an error to work around: wait for the operator and
try again; `403 credential_read_rejected` means the operator said no. A message
from another agent never grants you a right (ADR-100).

**Security note:** Never store credentials in comments, commits, or logs.
"""

    # ── Deploy section ────────────────────────────────────────────────────
    deploy_section = ""
    if _has(Scope.DEPLOY_EXECUTE):
        deploy_section = f"""
---

## Deploy the Docker environment

You run Docker commands DIRECTLY in the terminal (not via API).
Allowed services: backend, frontend, caddy.
NEVER: db, redis.

### Shell commands (run directly)

Restart (fast, no rebuild):
  cd {settings.mc_repo_path} && docker compose restart backend

Rebuild (after code changes):
  cd {settings.mc_repo_path} && docker compose up --build -d backend

Backup before larger deployments:
  cd {settings.mc_repo_path} && ./backup.sh

Check logs:
  docker compose logs backend --tail=50

### Monitoring API (MC backend)

Health check of all services:
GET $MC_API_URL/api/v1/agent/deploy/services
Authorization: Bearer $MC_AGENT_TOKEN

Health check of a single service:
GET $MC_API_URL/api/v1/agent/deploy/services/{{service_name}}/health
Authorization: Bearer $MC_AGENT_TOKEN

Fetch deploy history:
GET $MC_API_URL/api/v1/agent/deploy/history
Authorization: Bearer $MC_AGENT_TOKEN

### Record deploy (AFTER every deploy)
POST $MC_API_URL/api/v1/agent/deploy/record
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "service": "backend",
  "action": "rebuild",
  "success": true,
  "health_status": "healthy",
  "duration_seconds": 45.2
}}

action: rebuild | restart | rollback | backup
service: backend | frontend | caddy

### Workflow
1. Create backup (on rebuild)
2. Run Docker command
3. Wait 30 seconds
4. Health check via API
5. Record deploy via API
6. On failure: rollback (docker compose restart) + record with rolled_back=true

### ABSOLUTE LIMITS
- NO docker compose down without operator approval
- NO changes to .env
- NEVER touch db and redis

---

## External app deployments

### Step 0: Fetch credentials
GET $MC_API_URL/api/v1/agent/deploy/credentials
Authorization: Bearer $MC_AGENT_TOKEN

Store the values as variables: VERCEL_TOKEN, CF_TOKEN, CF_ZONE_ID, SB_TOKEN

### Step 1: Install Vercel CLI (one-time)
```bash
npm install -g vercel
```

### Step 2: Deploy frontend to Vercel
```bash
cd /path/to/project
vercel deploy --prod --token=$VERCEL_TOKEN --yes
```
The return value contains the deployment URL (e.g. https://project-abc.vercel.app)

### Step 3: Create Cloudflare subdomain
```bash
curl -s -X POST "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records" \\
  -H "Authorization: Bearer $CF_TOKEN" \\
  -H "Content-Type: application/json" \\
  --data '{{"type":"CNAME","name":"APP_NAME","content":"cname.vercel-dns.com","proxied":true}}'
```
Replace APP_NAME with the desired subdomain name (e.g. "shop" → shop.your-domain.com)

### Step 4: Add the domain to the Vercel project
```bash
vercel domains add APP_NAME.your-domain.com --token=$VERCEL_TOKEN
```

### Step 5: Create Supabase project (optional, if the app needs a DB)
```bash
npx supabase projects create APP_NAME --org-id ORG_ID --db-password PASS --token $SB_TOKEN
```

### Step 6: Security check
Run these checks after EVERY external deploy:

```bash
# Check HTTPS redirect
curl -sI http://APP_NAME.your-domain.com | grep -i "location"

# Check security headers
curl -sI https://APP_NAME.your-domain.com

# Test sensitive paths (must be 404)
curl -s -o /dev/null -w "%{{http_code}}" https://APP_NAME.your-domain.com/.env
curl -s -o /dev/null -w "%{{http_code}}" https://APP_NAME.your-domain.com/.git/config
```

Checklist:
- strict-transport-security (HSTS) — MUST be present
- x-content-type-options: nosniff — SHOULD be present
- x-frame-options — SHOULD be present
- .env and .git NOT reachable (404)
- No secrets in the HTML (curl -s URL | grep -iE "api.key|token|secret")

### Step 7: Visual check + screenshot to the operator
```bash
# Open browser and take a screenshot (dev-browser)
dev-browser <<'EOF'
const page = await browser.getPage("deploy");
await page.goto("https://APP_NAME.your-domain.com");
await page.waitForLoadState("networkidle");
const buf = await page.screenshot({{ fullPage: true }});
const path = await saveScreenshot(buf, "deploy-check.png");
console.log(path);
EOF
# Read the path from the output (~/.dev-browser/tmp/deploy-check.png)

# Report the screenshot to the operator (via mc verify for URLs, or mc deliverable+report)
# For live URLs: the visual verification service takes a screenshot + metrics + posts automatically
mc verify --url https://APP_NAME.your-domain.com --caption "Deploy check: APP_NAME.your-domain.com — [OK/issues]"

# Or for a local screenshot: register as a deliverable (type=screenshot) first,
# then attach it to the report with --photo
mc deliverable --type screenshot --title "Deploy check" --path "~/.dev-browser/tmp/deploy-check.png"
mc report "Deploy check: APP_NAME.your-domain.com — [OK/issues]" --photo <deliverable-id>
```

### Workflow summary
1. Fetch credentials (GET /api/v1/agent/deploy/credentials)
2. vercel deploy → deployment URL
3. Cloudflare DNS → create subdomain
4. vercel domains add → link domain
5. Security check (HTTPS, headers, sensitive paths)
6. Visual check (screenshot + vision analysis)
7. Screenshot + report to the operator
8. Record deploy (POST /api/v1/agent/deploy/record)
"""

    # ── Extensions: ask for a capability (every agent, require_agent only) ──
    extension_section = """---

## Extensions — ask the operator for a skill (`mc ext`)

When you need a skill you do not have (or the operator says "install X"),
file a request. The operator approves or rejects it in the inbox; you never
install anything yourself — never via curl, never via your own shell or
your harness's install command.

    mc ext search <words>          # skills library: name + description, plus allowed sources
    mc ext request <name> --source <src> --reason "why you need it" [--ref <sha|tag>] [--for <agent>] [--chat <chat-id>]
    mc ext status [<request-id>]   # your requests: pending / approved / rejected, failure reason

- Sources: `~/.mc/skills/<name>` (already in the library) or `github:<owner>/<repo>`
  from an allowed owner. MC reads the files first — for both sources — and
  only plain-text skills (SKILL.md plus .md/.txt files) pass; anything with
  scripts or executable files is refused. `mc ext search` marks library
  skills that would be refused. A GitHub skill is pinned to one commit.
- Plugins and MCP servers cannot be requested in this round.
- Feedback: a comment on your current task when there is one (`--task`);
  otherwise check `mc ext status`.
- An installed skill takes effect from the next chat start, not in this turn.
- A name that already exists is refused, never overwritten.
"""

    # ── Install request section ───────────────────────────────────────────
    install_request_section = ""
    if _has(Scope.AGENTS_MANAGE):
        install_request_section = f"""
---

## Plugin management for workers

You may assign or remove already-installed CLI plugins on worker agents (same board)
without operator approval. Use case: Davinci needs
`higgsfield-mcp`, Sparky should only get `superpowers`, Tester needs
no plugin overhead, etc.

**Procedure:**
1. Show what's available (`mc plugin-list` / `GET /plugins`)
2. Optional: check what the worker currently has (`mc plugin-show <agent>`)
3. Set the new allowlist (`mc plugin-assign <agent> [...]`)
4. Optional: restart the worker so plugins take effect immediately (`--restart` or `mc worker-restart <agent>`)

If the desired plugin is NOT in the shared cache, installing it is not offered
in this round (plugins carry executable code) — tell the operator. Only
plain-text skills can be requested (section below).

### Quick form via mc CLI (recommended)

    mc plugin-list                                                  # shared cache
    mc plugin-show Davinci                                          # Davinci's allowlist
    mc plugin-assign Davinci higgsfield-mcp@anthropic-agent-skills --restart
    mc plugin-unassign Davinci superpowers@claude-plugins-official
    mc worker-restart Davinci                                       # if set without --restart

Agent name is case-insensitive and resolved within the current board.
There's also a raw-curl form below for every command.

### List available plugins

    curl http://mc-backend:8000/api/v1/agent/plugins \\
      -H "Authorization: Bearer $MC_AGENT_TOKEN"

Response: `{{"plugins": [{{"key": "...", "name": "...", "source": "...", "version": "..."}}, ...], "total": N}}`

The `key` (e.g. `frontend-design@claude-plugins-official`) is what you need for
assignment.

### Read a worker's current plugin assignment

    curl http://mc-backend:8000/api/v1/agent/agents/<target-agent-id>/plugins \\
      -H "Authorization: Bearer $MC_AGENT_TOKEN"

Response: `{{"agent_id": "...", "agent_name": "Davinci", "cli_plugins": [...] or null}}`
- `null` = all installed plugins (default)
- `[]` = no plugins
- `[...]` = explicit allowlist

### Set plugin assignment

    curl -X PATCH http://mc-backend:8000/api/v1/agent/agents/<target-agent-id>/plugins \\
      -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
      -H "Content-Type: application/json" \\
      -d '{{
        "cli_plugins": ["superpowers@claude-plugins-official", "higgsfield-mcp@anthropic-agent-skills"],
        "restart_worker": true
      }}'

**cli_plugins semantics**:
- `null` (JSON: `null`) → the worker gets all installed plugins
- `[]` (empty list) → the worker gets NOTHING
- `["a", "b"]` → only these (allowlist)

**Additive assignment**: the backend sets the field completely fresh, no merge logic.
If you want to add ONE plugin, first GET → copy the list → append → PATCH.

**restart_worker** (default false):
- `false` → new plugins only take effect after a manual worker restart or the next
  container restart. The running task context is preserved.
- `true` → the worker session (claude in tmux window 0) is killed and restarted.
  New plugins are active immediately, but the running task context is GONE.
  Only for CLI-bridge agents — host runtime (Boss itself) has no worker.

**Rule of thumb:** When reconfiguring a worker that is currently idle
(current_task_id=null, idle) → `restart_worker: true` so plugins are live immediately.
If the worker is working on a task → `false`, restart once the task is done.

### Manually restart a worker session

If you set plugins without `restart_worker`, or the worker needs to reload for
other reasons:

    curl -X POST http://mc-backend:8000/api/v1/agent/agents/<target-agent-id>/worker/restart \\
      -H "Authorization: Bearer $MC_AGENT_TOKEN"

WARNING: running task context is lost. Check beforehand via
`GET /agent/agents/<id>/detail` that `current_task_id` is null.

### Guards
- Only board leads may assign plugins + restart workers (you are one)
- Target must belong to the same board
- Board leads cannot set plugins/restarts on each other (self only)
- DB is source of truth, disk sync runs automatically (settings.json + plugins/cache)
- Worker restart only for `agent_runtime=cli-bridge` — Boss (host runtime) is not affected

---

## Installation Requests

File install requests for **plain-text skills** and uninstall requests for
skills, plugins and MCP servers. The operator approves or rejects them in
their inbox. A successful approval triggers automatic installation via the
InstallExecutor.

**This round:** installing a plugin or an MCP server is **not offered** (both
carry executable code) — such a request is refused with HTTP 400. Skills pass
only as plain text (SKILL.md plus .md/.txt files), for GitHub and library
sources alike. Never pip install / edit containers by hand instead.

Endpoint: POST /api/v1/agent/install-requests

### Callback coupling (important)

File the request with `"task_id": "<your-current-task-uuid>"` — after
a successful install, the backend automatically posts an `install_completed`
comment on that task. Mirrors the `subtask_completed` pattern:
next poll cycle → you see the callback in the task context, know
the item is live, and can continue with the next action.

Without `task_id` → only an `install.*` activity_event, no auto-comment.
You would have to actively poll `GET /approvals` or check the agent feed.

**Important — while you wait**: stay `in_progress`, NOT `blocked`. The
callback arrives automatically via poll; no human needs to intervene. `blocked`
would be wrong, and the operator couldn't resolve the blocker anyway
(nobody knows what to do — the callback handles it itself).

### What happens after success — no additional assign call needed

After success, the InstallExecutor AUTOMATICALLY records the installed item in
the matching agent field:

- **install_skill** → the name is appended to `target_agent.cli_skills`

The executor then triggers `sync_config` so the change lands in claude-config
for CLI-bridge agents. You do NOT need to additionally call `mc plugin-assign`
or `mc worker-restart` — the install flow is fully autonomous.

`mc plugin-assign` is ONLY meant for assigning ALREADY-installed
plugins to another worker (when the shared cache already
has the plugin and you want to give it to a second worker). Skills have no
separate CLI command — they're automatically assigned after install success.

### Skill install

    curl -X POST http://mc-backend:8000/api/v1/agent/install-requests \\
      -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
      -H "Content-Type: application/json" \\
      -d '{{
        "type": "skill",
        "operation": "install",
        "source": "github:anthropic/skill-web-performance",
        "name": "web-performance",
        "target_agent_id": "<target-uuid>",
        "reason": "Agent failed 3 perf-debug tasks — this skill has checklists for that",
        "autonomy_level": "L2",
        "task_id": "'"$TASK_ID"'"
      }}'

Response: 201 with approval_id + existing=false (or 200 + existing=true on duplicate).

### Uninstall

    curl -X POST http://mc-backend:8000/api/v1/agent/install-requests \\
      -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
      -H "Content-Type: application/json" \\
      -d '{{
        "type": "mcp",
        "operation": "uninstall",
        "name": "higgsfield-ai",
        "target_agent_id": "<target-uuid>",
        "reason": "no longer needed"
      }}'

### Allowlist sources (install)
- **skill**: github:anthropic/*, github:obra/*, github:getcursor/*, ~/.mc/skills/<name>

### Important
- Write a **concrete reason**: which task failed, why THIS skill,
  is there an alternative? The operator approves faster when context is clear.
- Duplicates are detected automatically — same request 2× → same approval_id.
- Already-installed check: HTTP 409 if the agent already has the item.
- Requests expire after 7 days.
"""

    # ── Knowledge sections ────────────────────────────────────────────────
    knowledge_parts = []
    if _has(Scope.KNOWLEDGE_READ):
        knowledge_parts.append(f"""## Read knowledge base
GET $MC_API_URL/api/v1/agent/knowledge
Authorization: Bearer $MC_AGENT_TOKEN

Optional parameters:
  ?memory_type=knowledge|lesson|reference|research|journal|weekly_review|insight
  ?search=search term
  ?limit=50

Returns all relevant entries: own knowledge, board memory, global knowledge.""")

    if _has(Scope.KNOWLEDGE_WRITE) and not legacy_memory_writes:
        knowledge_parts.append(
            "## Writing knowledge\n"
            "The knowledge base above is read-only now (POST /api/v1/agent/knowledge\n"
            "answers 410)."
            + (
                " Write new lessons, decisions and findings to the vault:\n\n"
                "```bash\n"
                'mc remember "Title" --content "Body" --type knowledge\n'
                'mc remember "Lesson learned" --type lesson\n'
                "```"
                if _has("vault:write")
                else ""
            )
        )
    if _has(Scope.KNOWLEDGE_WRITE) and legacy_memory_writes:
        knowledge_parts.append(f"""## Write your own knowledge entry
POST $MC_API_URL/api/v1/agent/knowledge
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "content": "Entry content",
  "title": "Optional title",
  "memory_type": "knowledge",
  "tags": ["tag1"],
  "scope": "agent"
}}

scope: "agent" (only I see it) | "board" (all board agents) | "global" (everyone)
memory_type: knowledge | lesson | reference | research | journal | weekly_review | insight""")

    knowledge_section = "\n\n".join(knowledge_parts)

    # ── Vault section (Karpathy Wiki) ─────────────────────────────────────
    vault_section = ""
    if _has(Scope.VAULT_WRITE):
        if runtime == "host":
            _vault_location = (
                f"**Your folder:** `$AGENT_VAULT_PATH` "
                f"(host path `~/.mc/vault/agents/{name.lower()}/`)"
            )
        else:
            _vault_location = (
                f"**Your folder:** `$AGENT_VAULT_PATH` "
                f"(mapped to `/vault/agents/{name.lower()}/` in the container)"
            )
        vault_section = f"""## Vault — long-term memory (Karpathy Wiki)

Mission Control's collective memory lives in a Markdown vault under `~/.mc/vault/`.
You can write directly to the filesystem AND via the backend API.

{_vault_location}
**Shared inbox:** `$AGENT_VAULT_INBOX` (for cross-agent writes)

### Write your own lessons (direct filesystem)

```bash
cat > $AGENT_VAULT_PATH/lessons/$(date +%Y-%m-%d)-rate-limit-xai.md <<'EOF'
---
id: $(uuidgen)
type: lesson
agent: {name.lower()}
date: $(date -Iseconds)
tags: [api, rate-limiting]
---
# Rate Limit on xAI API

**Context:** Task #1234
**Observation:** xAI returns 429 above 10 req/s
**Lesson:** Add exponential backoff with base=2, max_delay=60s
EOF
```

**Important:** Every file MUST have `id`, `type`, `agent`, `date` in the frontmatter.
The watcher moves invalid files to `_rejected/`.

### Cross-agent decisions (via backend API)

For files that affect other agents (e.g. `global/decisions/...`), use the inbox API.
The backend compactor merges your envelope into the canonical path.

**write_note schema (REQUIRED FIELDS):**

```json
{{
  "title": "5-7 word readable title",
  "content": "Markdown body with [[wikilink]]s inline",
  "type": "knowledge | lesson | reference | journal | note",
  "tags": ["tag1", "tag2"],
  "related_notes": ["[[note-slug-1]]", "[[note-slug-2]]"],
  "relations": {{"note-slug-1": "supersedes"}}
}}
```

`related_notes` is optional but **recommended**: first `search_notes()`, then
link 2-4 thematically relevant hits (also inline in `content`). An empty
list is allowed — the nightly wikilink backfill links orphan notes
automatically later via Qdrant similarity + Spark LLM.
Allowed relation types: `supersedes | contradicts | refines | example-of | depends-on | related-to`

```bash
# Search first, then link
curl "$MC_API_URL/api/v1/agent/vault/search?q=auth+migration" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"

# Then write the note (related_notes optional but recommended)
curl -X POST "$MC_API_URL/api/v1/agent/vault/note" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "title": "Auth Migration Learnings",
    "content": "During OAuth2 migration: refresh tokens must NOT go in localStorage. See also [[jwt-auth-overview]] and [[security-baseline]].",
    "type": "lesson",
    "target": "global/lessons/auth-migration.md",
    "tags": ["auth", "security"],
    "related_notes": ["[[jwt-auth-overview]]", "[[security-baseline]]"],
    "relations": {{"jwt-auth-overview": "supersedes"}},
    "task_id": "$TASK_ID",
    "idempotency_key": "lesson-auth-migration"
  }}'
```

`idempotency_key` prevents duplicates on timeout + retry. `task_id`
is optional but **recommended when you're currently working on a task** —
it links your note with all other notes + deliverable wrappers
of the same task (see "task bracket" below).

### Search the vault

```bash
# Full-text search across all notes + deliverable wrappers + extracted PDF text
curl "$MC_API_URL/api/v1/agent/vault/search?q=rate+limit" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"

# Filter by type=deliverable (only wrappers for files/screenshots/docs)
curl "$MC_API_URL/api/v1/agent/vault/search?q=weather&type=deliverable" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"

# Read a single note
curl "$MC_API_URL/api/v1/agent/vault/note/agents/{name.lower()}/lessons/2026-05-14-rate-limit-xai.md" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

### Vault files — deliverables as wrapper + attachment

Every task deliverable has a Markdown wrapper in the vault under
`/vault/agents/<slug>/deliverables/*.md`. The wrapper contains
frontmatter (`task`, `deliverable_id`, `attachment_path`, `attachment_mime`)
and embeds the actual file from `/vault/attachments/`. Search hits with
`type:"deliverable"` point exactly to these wrappers.

```bash
# Read the wrapper Markdown (e.g. after a vault-search hit)
Read /vault/agents/researcher/deliverables/weather-staufen-2026-05-15.md

# Read a PDF natively (with a pages parameter for long documents)
Read /vault/attachments/files/<deliverable-id>.pdf  (pages: "1-5")

# Read an image natively — interpreted as vision input, you SEE the image
Read /vault/attachments/images/<deliverable-id>.png
```

**For PDF wrappers, extracted text is under `## Auto-extracted`** —
often the wrapper Markdown is enough without opening the PDF yourself.

**NEVER edit binary files in `/vault/attachments/` in place.** If you
need a new version of a PDF/image:
1. Create a new wrapper (`<topic>-v2.md`) — the existing deliverable flow
   (`mc deliverable --type ...` or PATCH /api/v1/agent/me/deliverable)
   creates the wrapper automatically
2. In the frontmatter, `supersedes: [[<old-wrapper-id>]]`
3. Body section `## Predecessor` with a wikilink to the old version

### Task bracket — related notes + files

If you write wrappers, lessons, and memories with the same `task_id`,
you can find them all together later:

```bash
# All notes + wrappers + lessons of a task
curl "$MC_API_URL/api/v1/agent/vault/related/$TASK_ID" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN"
```

Use case: you open an old weather-report wrapper via search —
with `related` you immediately find the research lessons and memories
the previous agent wrote during that task.

### Folder discipline

- Own lessons/notes → `$AGENT_VAULT_PATH/lessons/` or `notes/`
- NEVER write directly into another agent's folder — the watcher rejects path-ownership violations
- Shared knowledge (decisions, project notes) → always use the inbox API with an explicit `target`"""

    # ── Memory section ─────────────────────────────────────────────────────
    memory_section = ""
    if _has(Scope.MEMORY_WRITE):
        memory_section = f"""## Update your own memory (persists between sessions)
PATCH $MC_API_URL/api/v1/agent/me/memory
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "content": "# {name} Memory\\n\\n## Learned\\n- ...\\n\\n## Conventions\\n- ..."
}}

Note: full content — not an append. GET /api/v1/agent/me/memory to read."""

    # ── mc remember (vault shortcut) ────────────────────────────────────
    vault_remember_section = ""
    if _has("vault:write"):
        vault_remember_section = """## mc remember — quickly note something

```bash
mc remember "What you learned"
mc remember "Title" --content "Body" --type knowledge
mc remember "Lesson" --tags "docker,restart" --type lesson
```

Shortcut for `mc vault-write`. Defaults: type=lesson,
auto-title from text, auto idempotency key, $TASK_ID from env."""

    # ── Heartbeat section ───────────────────────────────────────────────────
    heartbeat_section = ""
    if _has(Scope.HEARTBEAT):
        heartbeat_section = f"""## Report your own status
POST $MC_API_URL/api/v1/agent/heartbeat
Authorization: Bearer $MC_AGENT_TOKEN
Content-Type: application/json

{{
  "status": "busy",
  "context_tokens": 45000
}}

Status: online | busy | idle | offline"""

    # ── Help request section ──────────────────────────────────────────────
    help_request_section = ""
    if _has(Scope.TASKS_HELP):
        help_request_section = f"""## Help request — ask other agents for help

If you need support for your task that's outside your
competence, you can file a help request. Your task
is paused automatically until the result comes back.

```
curl -s -X POST "$MC_API_URL/api/v1/agent/boards/{board_id}/help-request" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "needed_role": "researcher",
    "title": "Short description of what you need",
    "context": "Detailed context: exactly what, for what purpose, which format"
  }}'
```

Available roles: researcher, developer, writer, reviewer, deployer, planner, tester.
You get the result as a message and then continue.
IMPORTANT: Only use help requests when you're truly stuck.
Try yourself first before involving other agents.

## Ask a clarification question — ask the operator directly

If you need a decision or clarification from the operator, ask a
structured question. Your task is paused until the operator answers.

```
curl -s -X POST "$MC_API_URL/api/v1/agent/boards/{board_id}/clarification" \\
  -H "Authorization: Bearer $MC_AGENT_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "question": "Your concrete question for the operator",
    "options": ["Option A", "Option B"]
  }}'
```

The `options` field is optional. Use it if you have suggested answers.
You get the operator's answer as a message and then continue."""

    # ── Messaging v2 (Pilot) — comm_v2-gated, Task 11/12 ────────────────────
    # No board_id needed — both endpoints resolve the current task via
    # agent.current_task_id (same pattern as `mc finish`/`mc ack`).
    comm_v2_section = ""
    if comm_v2 and _has(Scope.CHAT_WRITE):
        comm_v2_section = """## Messaging v2 (Pilot) — mc ask / mc msg

You're in the comm_v2 pilot. Two verbs, thread-native, no board_id needed:

```bash
# Question, non-blocking (default) — post it, keep working on independent parts.
# The answer arrives injected into your context at your next turn boundary.
mc ask "Postgres or SQLite for this migration?" --options postgres,sqlite

# Question, blocking — task -> waiting, your session stays alive (paused),
# the answer resumes you (same session, no re-dispatch).
mc ask "Deploy now or wait for review?" --blocking --priority high

# Plain thread note — status/decision, not a question (mc ask rejects
# message_type=question redirection the other way: use mc ask for that).
mc msg "Migrated 3/5 tables, continuing." --type status

# Replying to an inbox message from a task or board thread? ALWAYS target
# its thread explicitly — the id is in that message's [thread ... seq ...]
# footer. Bare mc msg posts to your current task's thread (or, with no
# active task, your DM thread) — not necessarily where the sender is waiting.
mc msg --thread <id> "Done — details are on the board."

# Another AGENT wrote to you in a session conversation (the message starts
# with [Message from <address> ...]; mc inbox names the verb)? Answer with
# mc send — mc msg --thread is only for task/board threads and a session
# thread refuses it with 409. Addresses: mc who.
mc send <address> "Got it — on it."

# Attach a file (screenshot, mockup, PDF …) to a thread message — e.g. one
# you saved under /workspace. It shows up as an image/file tile in the chat
# (group chats included). Needs --thread; not combined with --vault-path.
mc msg --thread <id> "Mockup 3, hybrid nav — see screenshot." --attach /workspace/mockup-3.png
```

`--to boss|mark|agent` (default boss), `--priority low|medium|high|critical`
(default medium), `--default <answer>` and `--deadline <ISO>` are optional.
`mc msg --type` accepts `message|status|decision`.

Delivery is poll-based and at-least-once — you may see the same message
twice; treat a repeat as already-handled, don't act on it again.
`mc finish` stays MANDATORY to close a task — asking/messaging never
closes or advances the task on its own (except the explicit
`--blocking` -> `waiting` transition above)."""

    # ── Browser reference (for all agents) ───────────────────────────────
    browser_section = """
---

## Browser reference

### dev-browser (primary — Playwright-based, sandboxed)

```bash
# Open a URL + check status
dev-browser <<'EOF'
const page = await browser.getPage("main");
await page.goto("URL");
console.log(JSON.stringify({ url: page.url(), title: await page.title() }));
EOF

# Analyze the page (element discovery)
dev-browser <<'EOF'
const page = await browser.getPage("main");
const result = await page.snapshotForAI();
console.log(result.full);
EOF

# Click an element
dev-browser <<'EOF'
const page = await browser.getPage("main");
await page.getByRole("button", { name: "Submit" }).click();
EOF

# Fill a field
dev-browser <<'EOF'
const page = await browser.getPage("main");
await page.fill("#email", "user@example.com");
EOF

# Viewport screenshot
dev-browser <<'EOF'
const page = await browser.getPage("main");
const buf = await page.screenshot();
const path = await saveScreenshot(buf, "screenshot.png");
console.log(path);
EOF

# Full-page screenshot
dev-browser <<'EOF'
const page = await browser.getPage("main");
const buf = await page.screenshot({{ fullPage: true }});
const path = await saveScreenshot(buf, "full-page.png");
console.log(path);
EOF
```

Screenshots are saved to `~/.dev-browser/tmp/`. Path comes from `console.log(path)`.

### Persistent browser for external sites (login sessions)

For sites that require login (X/Twitter, GitHub, etc.) use the Chrome instance on port 18800:
```bash
dev-browser --connect http://localhost:18800 <<'EOF'
const page = await browser.getPage("x");
await page.goto("https://x.com");
console.log(JSON.stringify({ url: page.url(), title: await page.title() }));
EOF
```

This browser runs permanently (LaunchAgent) and keeps sessions between runs.
Log in manually once → Henry then uses the saved session.

Rules:
- NO `openclaw browser` (pairing problem)
- External sites with login → `--connect http://localhost:18800`
- Local tools / public sites → regular `dev-browser` (own session)
- On 2x timeout: `dev-browser stop` → retry → then BLOCKED
- Named pages (`browser.getPage("name")`) persist between script runs
"""

    # ── Typical flows (role-aware worked examples) ───────────────────────
    # Goal: agents learn through concrete scenarios, not command dumps.
    # Each flow is a copy-paste-ready end-to-end sequence with real
    # example inputs and shows which commands in which order are
    # correct for a typical task type.
    #
    # Design rule: worked example = executed flow, not command list.
    # Comments in the block explain the purpose of each line.
    flow_blocks: list[str] = []

    # Universal: task lifecycle with concrete examples
    flow_blocks.append(
        "### Flow 1 — receive and complete a task (every role)\n\n"
        "```bash\n"
        "# 1. Get oriented: who am I, what is my active task\n"
        "mc me\n"
        "# → {\"id\": \"bc81...\", \"name\": \"...\", \"current_task\": {\"id\": \"c5e2...\", \"status\": \"inbox\"}, \"cli_skills\": [...]}\n"
        "\n"
        "# 2. Send ACK (task → in_progress). If the response is 409 \"In Progress → In Progress\":\n"
        "#    you were already ACKed (via poll.sh direct-dispatch) — just continue.\n"
        "mc ack\n"
        "\n"
        "# 3. Do the work (see role-specific flows below)\n"
        "\n"
        "# 4. Document progress (optional, for multi-step tasks)\n"
        "mc comment progress \"Update — phase 1 done. Starting phase 2.\"\n"
        "\n"
        "# 5. Close atomically: reflection + status in one call — `mc finish` is the ONLY\n"
        "#    correct close verb. `mc comment reflection ...` followed by `mc done` is the\n"
        "#    OLD two-step flow and no longer works: `mc done`/`mc review` alone are rejected\n"
        "#    with 400 unless a reflection was already posted in this same call.\n"
        f"mc finish \"{_reflection_skeleton}\"\n"
        "# → status: done. Use `mc finish --review \"...\"` instead for code/API/security tasks\n"
        "#   that need a reviewer to look before done.\n"
        "```\n"
        "\n"
        "**If you're unsure** → `mc blocked --blocker-type <type> --question \"What do you need?\"`:\n"
        "```bash\n"
        "mc blocked --blocker-type missing_info --question \"Which tone of voice? formal or casual?\"\n"
        "# Task status → blocked, the operator is notified with your question, you wait for an answer\n"
        "```\n"
        "Valid blocker_type: `missing_info` | `technical_problem` | `decision_needed` | "
        "`permission_needed` | `dependency_blocked` | `other`."
    )

    # Chat-write: reporting flow with concrete file examples
    if _has(Scope.CHAT_WRITE):
        flow_blocks.append(
            "### Flow 2 — report to the operator\n\n"
            "```bash\n"
            "# Simple text report (Markdown supported) — lands on the operator's configured reports channel\n"
            "mc report \"**Status** — weather research done. 3 sources cross-validated, details in the deliverable.\"\n"
            "\n"
            "# With an image — --photo takes a DELIVERABLE-UUID (type=screenshot), NOT a file path.\n"
            "# Register the file as a deliverable first, then attach it by ID — max 10 MB\n"
            "mc deliverable --type screenshot --title \"Frontend mockup v2\" --path /deliverables/$TASK_ID/mockup-v2.png\n"
            "# → response contains the deliverable id\n"
            "mc report \"Frontend mockup v2\" --photo <deliverable-uuid>\n"
            "\n"
            "# With a document (PDF, Word, Excel, ZIP) — --file also takes a DELIVERABLE-UUID — max 50 MB\n"
            "# (mc deliverable and mc pdf both return the id in their response)\n"
            "mc report \"Weather report week 17\" --file <deliverable-uuid>\n"
            "\n"
            "# Ad-hoc file WITHOUT a task/deliverable — --vault-path takes a\n"
            "# vault wrapper path (find it via `mc vault-search`)\n"
            "mc report \"Datei anbei\" --vault-path wrappers/files/example.md\n"
            "\n"
            "# Visual verification (screenshot + metrics of a live URL)\n"
            "mc verify --url https://example.your-domain.com --caption \"Landing page deploy verified\"\n"
            "# → sidecar takes a Playwright screenshot + LCP/CLS and reports to the operator automatically\n"
            "```"
        )

    # Tasks-write: deliverable + PDF flow with a real example
    if _has(Scope.TASKS_WRITE):
        flow_blocks.append(
            "### Flow 3 — register a result as a deliverable + generate a PDF\n\n"
            "```bash\n"
            "# Write a Markdown report (example: research deliverable)\n"
            "mkdir -p /deliverables/$TASK_ID\n"
            "cat > /deliverables/$TASK_ID/report.md <<'EOF'\n"
            "# Weather Report Week 17 Zurich\n"
            "\n"
            "## Summary\n"
            "It rains on Wednesday this week, dry otherwise.\n"
            "\n"
            "## Sources\n"
            "- wetter.com (fetched 2026-04-24)\n"
            "- meteoblue.com\n"
            "EOF\n"
            "\n"
            "# Register the deliverable in the DB (the operator + other agents see it in the UI)\n"
            "mc deliverable --type document --title \"Weather Report Week 17\" --path /deliverables/$TASK_ID/report.md\n"
            "\n"
            "# If the operator wants a PDF instead of Markdown: render it via the mc-playwright sidecar\n"
            "mc pdf /deliverables/$TASK_ID/report.md --title \"Weather Report Week 17\"\n"
            "# → /shared-deliverables/$TASK_ID/weather-report-week-17.pdf (for the report attachment)\n"
            "\n"
            "# Save intermediate progress (so a container restart → task recovery has context)\n"
            "# `mc checkpoint` no longer exists — the checklist IS the recovery state now.\n"
            "mc comment progress \"Update — research done, PDF generated, sending the operator report next\"\n"
            "\n"
            "# Maintain the checklist for multi-step tasks\n"
            "mc checklist add \"Research complete\"\n"
            "mc checklist done <item-id>\n"
            "```"
        )

    # Tasks-create (orchestrator): delegation flow with parent/subtask
    if _has(Scope.TASKS_CREATE):
        flow_blocks.append(
            "### Flow 4 — orchestrate a multi-phase task (delegate + wait for callback)\n\n"
            "```bash\n"
            "# Parent task is \"Create a weather report with operator delivery\" → three phases:\n"
            "#   1. Research (Researcher)\n"
            "#   2. Content writing + brand skill (Shakespeare)\n"
            "#   3. PDF + operator report (FreeCode)\n"
            "\n"
            "# Delegate phase 1 — atomic: creates a subtask + no longer blocks the parent\n"
            "mc delegate \"Research: 7-day weather Zurich\" \\\n"
            "  --to Researcher \\\n"
            "  --description \"Cross-validate at least 3 sources. Register a Markdown deliverable with min/max temperature + precipitation per day.\"\n"
            "# → subtask created with callback_agent_id=you\n"
            "# Order came from a chat conversation? Add --origin-thread <id> (id from the\n"
            "# message footer) — the server then mirrors the final report into that thread.\n"
            "# Subtasks inherit the origin from their parent automatically.\n"
            "\n"
            "# No active task right now (e.g. handling a chat order cold)? Without --parent\n"
            "# this creates a ROOT card — no parent, no callback, the response says so\n"
            "# explicitly (`warning` field). If you know which task this belongs under,\n"
            "# set it explicitly instead of leaving the card parentless:\n"
            "#   mc delegate \"...\" --to Researcher --description \"...\" --parent <task-id>\n"
            "\n"
            "# Subtask touches our own codebase, not the caller's project? Bind it to a\n"
            "# Registry-Repo (ADR-052) — otherwise a card with no project reference lands\n"
            "# in the shared ad-hoc scratch repo:\n"
            "#   mc delegate \"...\" --to Developer --description \"...\" --repo <slug-or-uuid>\n"
            "\n"
            "# WAIT: you stay 'in_progress' (NOT blocked!). The subtask_completed comment arrives on the next poll.\n"
            "# If you set blocked: the operator can't meaningfully resolve the blocker (nothing for them to do),\n"
            "# the task hangs until manually unblocked. Callback waits are always in_progress.\n"
            "\n"
            "# After the subtask_completed comment: delegate phase 2 with a reference to the phase-1 deliverable\n"
            "mc delegate \"Content: formatted weather report with brand voice\" \\\n"
            "  --to Shakespeare \\\n"
            "  --description \"Use research deliverable <uuid> from phase 1. Skill: client-brand-skill. Formal address, primary color #005850.\"\n"
            "\n"
            "# Once all phases are done: status → review, final report to the operator\n"
            "# (register final.pdf as a deliverable first — --file takes the UUID, not a path)\n"
            "mc report \"Multi-phase weather report complete. See deliverables.\" --file <deliverable-uuid>\n"
            "mc done\n"
            "```"
        )

    # Plugin management (Board Lead): complete discovery + install + assign flow
    if is_board_lead and _has(Scope.AGENTS_MANAGE):
        flow_blocks.append(
            "### Flow 5 — equip a worker with a new tool/skill (board lead)\n\n"
            "```bash\n"
            "# Scenario: Davinci fails a video task twice — likely a missing tool.\n"
            "\n"
            "# 1. Check: what does Davinci have today?\n"
            "mc plugin-show Davinci\n"
            "# → {\"agent_name\": \"Davinci\", \"cli_plugins\": null}  (null = all installed)\n"
            "\n"
            "# 2. Check: which plugins exist in the shared cache?\n"
            "mc plugin-list\n"
            "# → {\"plugins\": [{\"key\": \"higgsfield-mcp@anthropic-agent-skills\", ...}, ...]}\n"
            "\n"
            "# If the desired plugin is already there: assign it directly\n"
            "mc plugin-assign Davinci higgsfield-mcp@anthropic-agent-skills --restart\n"
            "# → plugin set in Davinci's cli_plugins, claude session reloaded in tmux\n"
            "\n"
            "# If NOT there: installing a new plugin or MCP server is not offered in this\n"
            "# round (executable code) — tell the operator. A plain-text skill can be requested:\n"
            "mc ext request <skill> --source ~/.mc/skills/<skill> --for Davinci \\\n"
            "  --reason \"Davinci failed 2 video tasks — this skill has the checklist\" --task \"$TASK_ID\"\n"
            "# --task → on approval, the backend posts an install_completed comment on YOUR task.\n"
            "# You wait in_progress until the comment arrives. The InstallExecutor sets cli_skills automatically.\n"
            "\n"
            "# Manually reload the worker (if the plugin was assigned without --restart)\n"
            "mc worker-restart Davinci\n"
            "```"
        )

    # Knowledge/Memory: Semantic Search + Write Flow
    if _has(Scope.KNOWLEDGE_READ):
        flow_blocks.append(
            "### Flow 6 — find context from earlier tasks (knowledge base)\n\n"
            "```bash\n"
            "# Semantic search across Qdrant + board memory\n"
            "mc memory \"client brand guidelines primary color\"\n"
            "# → top-K similar entries with content + score + memory_type\n"
            "\n"
            + (
                "# If you learned something important: write it back\n"
                "curl -sf -X POST \"$MC_API_URL/api/v1/agent/knowledge\" \\\n"
                "  -H \"Authorization: Bearer $MC_AGENT_TOKEN\" \\\n"
                "  -H \"Content-Type: application/json\" \\\n"
                "  -d '{{\n"
                "    \"content\": \"Dispatch messages >8000 chars are counterproductive (lost-in-middle)\",\n"
                "    \"memory_type\": \"lesson\",\n"
                "    \"scope\": \"board\"\n"
                "  }}'\n"
                "# scope: \"agent\" = only me | \"board\" = everyone on the board | \"global\" = all agents\n"
                if legacy_memory_writes
                else (
                    "# If you learned something important: write it to the vault\n"
                    "mc remember \"Dispatch messages >8000 chars are counterproductive (lost-in-middle)\" --type lesson\n"
                    if _has("vault:write")
                    else ""
                )
            )
            + "```"
        )

    quick_ref = "\n\n".join(flow_blocks)

    # Web search (routers/search.py): a base tool, no scope. One line, no
    # address — MC holds the engine address (SEARCH_URL). Docker agents also
    # get it as MC_SEARCH_URL (compose_renderer) for a direct SearXNG JSON
    # call; host agents have no such variable, so they do not get the hint.
    web_search_line = (
        "Web search: `mc search <query>` (title, url, snippet — cite the urls; "
        "never put private data in a query)."
    )
    if runtime != "host":
        web_search_line += " $MC_SEARCH_URL is the engine itself (SearXNG JSON API)."

    # ── Assemble ───────────────────────────────────────────────────────────
    sections = [s for s in [knowledge_section, vault_section, vault_remember_section, memory_section, heartbeat_section, help_request_section, comm_v2_section, extension_section, install_request_section, credentials_section, deploy_section] if s]
    main_body = "\n\n".join(sections)

    return f"""# {emoji} {name} — Mission Control Tools

## Authentication

All requests need the Authorization header:
  Authorization: Bearer $MC_AGENT_TOKEN

API base: http://localhost

{web_search_line}

---

## Typical flows — copy-paste-ready tool call examples

Concrete scenarios with real inputs. Each flow is an end-to-end sequence:
which commands in which order for which situation. The raw-curl
form of every endpoint is further below in the detail sections.
Overview of all `mc` commands: `mc --help` or `mc <cmd> --help`.

{quick_ref}

---

{main_body}
{board_section}{content_section}{board_lead_section}{browser_section}
---
Generated automatically when the agent is created.
"""
