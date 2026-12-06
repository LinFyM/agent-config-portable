---
name: formal-training-launch
description: Use before an expensive canonical ML run whose outputs will be retained as scientific, comparison, or production evidence, or before resuming such a run under a materially changed contract. Skip exploratory experiments, smoke checks, disposable profiling, and ordinary evaluation, indexing, or cache work unless the project explicitly designates their outputs as canonical.
---

# Formal Training Launch

Create one concise, auditable launch record before consuming significant GPU
time or storage for a canonical run. This is a launch-contract guardrail, not a
planning, debugging, long-run persistence, or approval workflow. Do not turn
exploratory work into formal-run paperwork or load overlapping workflow skills
merely because the run uses GPUs.

Reuse the existing record for the same run identity or unchanged resume. Update
only fields whose command, inputs, outputs, devices, scale, or scientific
contract changed materially; do not recreate the contract on every poll,
checkpoint, retry, or resume.

## Preflight

Record in the active task plan or run summary:

- canonical workspace, branch, commit, and relevant local changes;
- exact command, environment, model and data provenance;
- run scale in meaningful units such as rows, tokens, epochs, or questions;
- output and temporary roots plus a storage estimate;
- device allocation, execution mode, and the comparable end-to-end measurement or resource constraint behind that choice;
- upstream artifact dependencies and required validation;
- metric, evaluation split, and comparison contract;
- resume policy and handling of invalid or superseded outputs.

Use existing project documentation rather than creating another dashboard or
wrapper. Do not ask again merely because the run is formal or expensive. Ask
only when an unresolved choice or a change from the authorized contract
materially alters cost, scientific validity, shared-resource use, or destructive
overwrite behavior.

## Launch And Resume

- Run the host's focused live GPU and storage checks immediately before launch.
  These are data checks, not additional workflow ceremonies.
- Confirm the recorded command and paths match what is actually executed.
- On an unchanged resume, validate only drift-prone live state plus checkpoint
  integrity, required provenance or alignment, and output destination. Do not
  repeat the full launch record.
- Reuse only artifacts compatible with the current contract; label reused results separately from newly run results.
- When available capacity could shorten the run, use comparable timings to choose physical parallelism while preserving logical batches, optimizer updates and evaluation. Revisit the allocation at a safe boundary when availability or measured costs change.

## Monitoring

For a run that can outlive the turn, use `experiment-wakeup` at launch or handoff. The run record identifies its supervisor and terminal event. When a completion event or a fault calls for inspection, check the relevant evidence, including placement, outputs, data or checkpoint identity, non-finite metrics and storage.

At handoff, update the existing run record with the current status, selected or
resumable point and its consumer. Apply the project's checkpoint expiry rule
as each successor becomes usable. When the scientific decision retires the
method, complete its `workspace-cleanup` closeout across deployments.
