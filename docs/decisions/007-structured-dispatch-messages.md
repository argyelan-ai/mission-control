# ADR-007 — Structured Dispatch Messages with Curl Callbacks

**Status:** Accepted
**Date:** 2026-02
**Scope:** Backend/Dispatch

_Translated from German 2026-12; content unchanged._

## Context

The original dispatch messages were short, unstructured prompts:
> "New task: Fix bug XYZ. Task ID abc-123."

Problems:
1. **The agent hallucinated API calls**: Without concrete curl examples, the agent invented URLs that did not exist at all
2. **Context was missing**: The agent did not know what the board does, which conventions apply, which memories are relevant
3. **No audit trail**: Prompts too short to trace what the agent was supposed to know
4. **The agent needed follow-up questions**: "How do I post a comment?" → additional RPC round trips
5. **Review context gone**: On review rejection, everything had to be sent again

## Decision

**Structured dispatch messages** (~8000 characters, produced in `_build_dispatch_message()`) contain:

1. **Identity reminder**: "You are {agent_name}, {role}. Board: {board_name}."
2. **Task details**: Title, description, priority, tags, deadlines
3. **Project context**: If the task belongs to a project → project description, GitHub URL, current phase
4. **Board memory**: Top 3-5 relevant entries (knowledge, decision, lesson) from `board_memory`
5. **Agent lessons**: The agent's private learnings that match the task tags
6. **Intelligence**: Relevant failure patterns, agent performance warnings
7. **Git section**: If the git workflow is active → branch name, workspace path, push instruction
8. **Self-contained curl callbacks**: Concrete, 1:1 copyable commands for ACK, progress, checkpoint, completion, blocker. With `$MC_API_URL` + `$MC_TOKEN` as env vars (the agent already has them)
9. **Comment protocol**: Update/Evidence/Next format explained
10. **ACK instruction**: "Confirm IMMEDIATELY with PATCH status: in_progress — before you do anything else"
11. **Callback expectations**: "If blocked for 5 min → status: blocked with a reason"

Every curl command uses the **Python heredoc pattern** instead of inline JSON (see feedback_soul_md_api_calls.md):
```bash
python3 -c "import json; print(json.dumps({'content': '...', 'comment_type': 'progress'}))" > /tmp/mc_payload.json
curl -s -X POST "$MC_API_URL/..." -H "Authorization: Bearer $MC_TOKEN" --data @/tmp/mc_payload.json
```

## Alternatives

- **A: Short prompts, the agent fetches context itself** → rejected because of additional RPC round trips + hallucinations
- **B: Complete TOOLS.md + SOUL.md in every message** → rejected because too long (20k+ tokens) + redundancy
- **C: JSON-structured messages** → rejected because hard for the agent to read, loses the natural-language advantages
- **D: Template + placeholders** → too rigid, cannot react to task-specific context

## Consequences

### Positive
- **Hallucination prevention**: Curl commands are 1:1 copyable, the agent does not guess URLs
- **Self-contained**: The agent needs no additional info and can start right away
- **Context-aware**: Board memory + lessons + intelligence flow in
- **Audit trail**: The dispatch message is an artifact (worth testing, debugged)
- **Template-driven**: `_build_dispatch_message()` is a pure function, testable
- **Fetchable in parallel**: Context is loaded at the same time via `asyncio.gather()` (board memory + lessons + intelligence), fast

### Negative
- **Message size**: 8000+ characters per dispatch → "Lost in the Middle" risk
- **Token cost**: Every task causes 2-3k tokens just for the context
- **Maintenance effort**: `_build_dispatch_message()` must be updated along with template changes
- **Curl drift**: When API endpoints change, messages in old tasks are stale (but not critical, the agent works on the new task, not the old one)
- **Inline JSON danger**: Originally curl with inline `-d '...'` → broke on Markdown characters in the prompt. Today python3 heredoc. Regression risk with careless changes.

## References

- Code: `backend/app/services/dispatch.py:_build_dispatch_message()` + `_load_dispatch_context()`
- Regression fix: feedback_soul_md_api_calls.md — "python3+json.dumps for POST, never curl inline JSON"
- Comment protocol: CLAUDE.md "Progress-Kommentar Format" + agent soul templates
- Related: ADR-001 (Dispatch ACK — is part of the message), ADR-004 (Board Memory Loading), ADR-002 (Subagent Dispatch — review rejection reuses the message)
