---
name: using-git-worktrees
description: Isolate overlapping writers, branch operations or independent implementations in Git worktrees, then integrate and retire the task's checkout and refs.
---

# Using Git Worktrees

## Decide and isolate

Check the repository root, branch, status and concurrent writers (including `agent-bridge board show --cwd .` when multiple agents share the host). Give each independent writer an exclusive checkout. Reuse a suitable existing or runtime-provided worktree. Read-only work and disjoint edits with a single writer and no branch switch can use the current checkout. Keep tightly coupled changes together.

Identify the base revision, integration target, ownership and repository conventions. For a new checkout, use the project's naming and placement or an existing user worktree root. For project-local placement, verify the parent directory is ignored with `git check-ignore`. A material storage or ownership choice may need the user's input.

```bash
git worktree add -b <agent>/<topic> <path> <base-ref>
git -C <path> rev-parse --show-toplevel
git -C <path> status --short --branch
```

Verify the working directory and branch before editing, especially with concurrent writers. Run the needed setup and baseline checks. Record pre-existing failures. Follow project placement for formal runs and canonical artifacts.

## Integrate and clean up

- Verify the scoped diff and tests and integrate the requested work. Rebase only a clean, agent-created task branch. For a user-owned or ambiguous branch, use a history-preserving merge or obtain permission for a required rewrite.
- At delivery confirm integration by ancestry or patch equivalence. Check the actual published tip, consumers, and any tracked, untracked or ignored work in the checkout. Close the task's development tree and both local and published task refs. Guard remote deletion against a concurrent advance and verify the resulting refs and registration.
- Retire a frozen deployment checkout when its reader finishes. Record the consumer and exit event of an exception and close it at that event. Migrate a live chat binding, verify its persisted directory and actual shell directory, and archive managed worktrees through the app. Preserve unresolved edits.
- For a backlog or project-wide retirement, use [workspace-cleanup](../workspace-cleanup/SKILL.md#git-lifecycle-cleanup) to reconcile all clones, deployments and storage.
