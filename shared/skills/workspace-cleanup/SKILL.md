---
name: workspace-cleanup
description: Use when a project abandons or replaces a method, when delivering work that retires an implementation, or when cleanup or accumulated storage needs attention. Retire obsolete code, documents, checkpoints, deployment copies and Git refs.
---

# Workspace cleanup

Start with the scope the user named. For a Git backlog, inspect branches, checkouts and their consumers. For a whole-workspace or storage cleanup, include owned external run and cache roots. For a code or documentation cleanup, trace entry points and references. An audit request calls for inspection and findings.

## Establish ownership and scope

- Inspect repository status and concurrent writers (including `agent-bridge board show --cwd .` when multiple agents share the host). Follow project state, launches, manifests and symlinks to identify each active or retired method, its owners and readers. Include known deployment clones when the request covers the project. A shared remote can serve several independent worktree registries and storage budgets.
- Recognize retirement from a recorded rejection, a successor that has taken over, or a result that meets the agreed stopping rule and closes the approach. A paused run may still have an assigned continuation. Use the current decision to reassess old keep lists. Select representative results from the agreed evaluation, comparison and scope. Keep the active recovery point and the assets each surviving result actually needs. The executor makes routine selections under the project's standing authority.
- Use current imports, commands, configurations, CI, documentation links, Git history and known external consumers. Dynamic plugins, recursive configuration inheritance, frozen runtimes and asset readers can have indirect dependencies.
- Once an approach is abandoned, record what was tried, its measured outcome or stopping reason, and the source commit in the existing Git history or research index. In the same handoff retire its binaries, original experiment outputs, replay machinery, source, dedicated tests, configs and docs across deployments wherever their purpose has ended. Follow the owner's standing scope without waiting for a separate cleanup request. Preserve shared inputs, current consumers and any specific external evidence commitment.
- Trace recurrence to its producer. For branches and worktrees this includes the delivering task's integration routine. For outputs it may include a cache writer, checkpoint policy, export or historical run root.

## Organize user and project directories

- Start with existing project roots, account conventions, filesystem boundaries and live consumers. Place project-only code, documentation, model weights, run records, environments and temporary output beneath that project on each deployment. Reuse an ignored runtime directory for large local files. Shared tools or datasets need independent consumers and one canonical location. Login and application settings follow the account's native locations.
- Move same-filesystem directories in place when possible. For cross-filesystem moves, verify the copy before removing its source. Trace launchers, restore commands, service units, live working directories, model manifests and chat bindings. Switch actual readers and test their ordinary entry points. A compatibility link needs a current reader and an exit event. An old path in a historical note can remain as provenance.
- Fix the writer that created the misplaced directory, including default output paths or temporary-directory settings. Remove empty containers and expired scratch files. Compare the visible roots on all affected volumes and record the purpose of each surviving top-level entry in the existing workspace guide.

## Git lifecycle cleanup

For a single task's integration, use the [worktree closeout](../using-git-worktrees/SKILL.md#integrate-and-clean-up). For a backlog or method retirement, reconcile the full set.

1. Inventory each clone's local heads, tags and worktree registrations against the remote's actual published refs. Inspect consumers, edits and ignored files. Identify whether each chat is active or archived, its working directory, attachment and actual checkout owner. A path under `.codex/worktrees` can be an ordinary Git checkout.
2. Establish each candidate's disposition from ancestry, accepted changes or a recorded method retirement. For squashes and cherry-picks, compare the affected blobs or paths and the merge resolution. Separate later edits in shared files from accepted work. Identify unique work before deleting a dirty tree.
3. Check active jobs, chat bindings and archived records before removing the checkout. On **Codex**, for an idle chat that needs a new working directory, preserve its scoped instructions and use the host's supported binding operation (`thread/settings/update` -> `thread/read` -> verify `pwd -P` via `thread/shellCommand`), and use app archival for managed trees. On **Antigravity**, check active conversations via `agent-bridge list --agent antigravity` before removing a workspace folder. Retire the old path once persisted bindings and actual shell directories agree. Keep unique commits reachable through Git history or a scoped native bundle.
4. Retire obsolete labels on both sides and update any surviving locator. Guard remote ref deletion against the expected object, including an annotated tag's own object. Recheck published refs, local refs, registrations and directories. Detaching a checkout keeps it registered.
5. For retained exceptions, record the real consumer and exit event in the existing ledger. For a storage cleanup, measure reclaimed and remaining space on the same basis across deployments.

## Source, documents and temporary files

Keep the implementation and documentation that current callers use. Retire obsolete entry points, exclusive fixtures and stale status narratives together with their references. Preserve invariant tests, shared utilities and the evidence selected for a surviving result. A brief Git record can be the entire deliverable for a discarded approach. Give a required compatibility path an identified consumer and a retirement event.

Prefer one retained output per deliverable. Locate short-lived diagnostics under the existing workspace temporary root while they have a user. Verify the scope and consumers before retiring task-owned scratch files, ignored outputs, logs or failed attempts. Track the active code, sealed evidence and still-readable assets separately.

Check local links from retained documents after moving or deleting their targets. Link a historical implementation to its source commit. Exercise the affected entry point, configuration or reader from its intended environment and new location. Preserve an active job's inputs while it uses them. Publish only evidence suitable for the repository's visibility.

## Large artifacts and recurring accumulation

When storage is in scope, follow [the storage audit](references/large-artifacts.md) for root accounting, full-resume and selected checkpoints, hardlinks, cache provenance, cold compression, original captures and safe verification. Measure actual bytes and per-user quota when relevant. Existing ownership and readers determine whether an asset may retire.

## Artifact Inventory Helper

The bundled read-only [inventory helper](scripts/inventory.py) identifies untracked and ignored candidates within its scan root. It leaves directory symlinks unresolved. Verify actual producers, external roots and consumers before acting. Run `inventory.py --help` for bounded scans, age filters and JSON output.
