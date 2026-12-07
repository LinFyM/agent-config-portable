---
name: dispatching-parallel-agents
description: Delegate bounded, independent subtasks to parallel Codex subagents when they save substantial elapsed time or are explicitly requested. For persistent cross-session roles, rosters, and inter-session messaging, use cross-agent-messaging (agent-bridge).
---

# Dispatching Parallel Codex Subagents

Use this skill for **within-session subagent delegation** (short-lived parallel workers spawned by the current Codex session). Persistent cross-session roles (research lead, fixed executor, brainstormer), active session rosters, and inter-session messaging across Codex and Antigravity are owned by `cross-agent-messaging` (`agent-bridge roster` / `board` / `send`).

## When to Spawn Subagents

- Delegate a bounded subtask only when it can run independently alongside useful main-agent work and will save substantial elapsed time after coordination, or when the user explicitly requests parallel workers.
- Use parallel tool calls directly for simple reads or small lookups instead of spawning a subagent.
- Keep tightly coupled design choices, user communication, and final integration with the main agent.

## Brief, Ownership & Isolation

- Give each subagent a concrete deliverable, exact context/paths it needs, limits, write ownership, and a clear stopping condition.
- Read-only subagents may share a checkout. Isolate concurrent writers with `using-git-worktrees` and track shared checkout edits on `agent-bridge board`.
- Use the runtime's model selection unless the user or applicable project instructions specify otherwise.

## Integration & Closeout

- The main agent inspects returned evidence, integrates verified work, retires any task worktrees/branches, and closes the assignment.
- Further delegation needs its own justification; competing implementations require an explicit user request.
- Keep decisions about history rewrites, ambiguous deletions, privilege changes, and production interruption with the lead/main agent and the user under applicable permission rules.
