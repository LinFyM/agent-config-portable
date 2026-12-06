---
name: dispatching-parallel-agents
description: Coordinate an established research lead and execution chat across assignments, results and handoffs. Also use for independent one-off work that benefits substantially from parallel subagents.
---

# Coordinate research sessions and parallel agents

## Long-Term Role Sessions

When a project has adopted a research lead and a fixed executor, use the pair at startup, on continuation and across design changes. Use the owner's chosen Astra Max for scientific planning and Sol Max for execution when that is the registered arrangement. Other projects can register their own models and enduring roles.

- **Lead.** Own the user relationship, research question, comparison, evidence and stopping conditions. Dispatch a bounded assignment to the fixed executor. Read the returned artifacts, decide what follows and communicate the decision. The lead owns scientific choices even when engineering execution moves to another host or chat.
- **Executor.** Own implementation, tests, resource utilization, runs, recovery, evidence, project records, workbench where applicable, and Git integration and retirement. Resolve ordinary engineering issues and continue within scope. Report completed findings, a real blocker or a decision that would change the scientific contract.
- **Taking over.** Read the current project ledger and latest human direction. Resolve role, thread ID, host, actual model/effort, working directory, sole write owner, active job or checkpoint, and next authorized action. Inherit outstanding callbacks and task branches or worktrees awaiting retirement. Reuse an existing suitable chat. Create or replace a persistent chat only within explicit user authorization. Verify the first actual turn and carry forward the original human authorization for exchanges. Keep current identities in the existing project ledger.
- **Dispatch and return.** Select the matching runtime transport:
  - **Codex ↔ Codex**: use `codex-session-messaging` for authorized cross-chat delivery and `wait_threads` when available.
  - **Antigravity internal**: use `invoke_subagent`, `send_message`, or `run_workflow` for same-platform subtasks.
  - **Cross-platform (Antigravity ↔ Codex)**: use `cross-agent-messaging` (`agent-bridge`) and track overlapping workspace ownership via `agent-bridge board`.
  The lead reads the evidence and decides whether the method continues, is selected or is retired. A retirement decision triggers the executor's `workspace-cleanup` closeout across deployments under the project's standing authority. The lead checks the resulting evidence and storage disposition.
- **Long jobs and interruption.** The executor uses `experiment-wakeup` when a job may outlive the turn. On an unexpected chat exit, reconcile the last project assignment with the supervisor and saved outputs before reassigning work. Honor a user stop at its stated scope. Keep one execution owner and transfer outstanding events and writes at handoff.

A role lasts across experiments. Additional persistent roles require a continuing responsibility and the owner's authorization. In a project with a single fixed executor, use its registered division of work.

## One-off parallel work

Delegate a bounded subtask only when it can run independently alongside useful main-agent work and will save substantial elapsed time after coordination, or when explicitly requested. Use parallel tool calls for simple reads. Keep tightly coupled decisions with the main agent.

Give each agent a concrete deliverable, the context it needs, limits, write ownership and a stopping condition. Read-only agents may share a checkout. Isolate concurrent writers with `using-git-worktrees`. Use the runtime's model selection unless the user or applicable instructions specify otherwise.

The main agent inspects the evidence, integrates the work and closes the assignment. Further delegation needs its own justification. Competing implementations require a user request. Keep decisions about history rewrites, ambiguous deletions, privilege changes and production interruption with the lead and the user under the applicable permission rules.
