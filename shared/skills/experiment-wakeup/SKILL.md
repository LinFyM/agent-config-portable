---
name: experiment-wakeup
description: Use when launching, resuming or handing off an autonomous experiment or batch that can outlive the current turn. Arrange a durable, one-shot wakeup of the responsible agent session (Codex or Antigravity) on completion, failure or interruption.
---

# Experiment wakeup

Before a long autonomous experiment starts, connect its **actual terminal event** to the session responsible for the next action. This applies to a single chat and to a project with a fixed executor. The executor owns the connection through handoff.

## Arm the event

1. Identify the run, stage and attempt, the scheduler job or service, the result location, and the receiving chat and host. Use the existing project launcher and its durable event if it already covers this attempt. A message to another chat needs the user's authorization for that exchange.
2. Attach one finalizer to the job supervisor or batch scheduler, outside the workload's failure domain. It must cover normal completion, nonzero exit and unexpected termination, including a killed main process. A shell trap inside the workload cannot observe its own SIGKILL. For remote jobs use an event source that survives loss of the initiating turn and SSH connection. If an agent loses contact, query the authoritative scheduler before classifying the job or dispatching its replacement.
3. Give the attempt one durable outcome record and one delivery receipt. Persist the run/attempt identity, terminal status and result location before delivery. On registration or handoff, check for an already published terminal event so a fast exit is still consumed. A scheduler's retained terminal state can provide the same guarantee. A transport outage leaves the record available for recovery.
4. Verify that the registered finalizer belongs to the job, its outcome destination is writable, and its configured interpreter, delivery path and recipient are available. Register before launch when the runner supports it. A long experiment needs this independent path even if the current turn initially remains open. Once armed, continue other authorized work or release the turn. Reserve a direct wait alone for bounded synchronous work. Use one event owner when changing how the session waits.

## Deliver and continue

Deliver a concise event with a stable attempt identifier and the path to the outcome. Use the target platform's receipt-aware delivery facility:
- **Codex recipient**: `agent-bridge send --to codex:<thread_id> --message-id <attempt_id> --message-file <path>` (preferred unified path), or bundled [scripts/notify_thread.py](scripts/notify_thread.py) when integrating with existing Codex queue/socket finalizers.
- **Antigravity recipient**: native background `run_command` reactive wakeup / `schedule` when managed inside the same Antigravity turn, or external callback via `agent-bridge send --to antigravity:<conversation_id> --message-id <attempt_id> --message-file <path>` (routed through the Hub-managed `agent-bridge` sidecar).

Keep one receipt per event. After an accepted or uncertain delivery, reconcile that receipt with the target before retrying. An outstanding event at a handoff belongs to the new owner only after the original route has been reconciled.

If the delivery endpoint can be offline, use an existing durable scheduler retry for the notification or consume pending outcomes when the endpoint reconnects. Retry a confirmed unsent message with the same receipt. Keep the workload and completed outputs separate from delivery recovery. Record the recovery path when handing off a pending notification.

On wakeup, read the scheduler exit and completion artifact. A successful process exit can still leave incomplete results. For a failure, identify the last complete checkpoint or finished item. Take the next authorized step once and record what was consumed. Honor explicit user stops and cancellations. A manual chat interruption and a running backend job have independent states. When the user's intent leaves resumption unclear, report the observed state before taking further action.

Use the stage event that changes the next decision. Multiple workers can report to one parent. Estimated finish times, periodic log reads and per-worker chat notifications add no delivery guarantee.

## Runner integration

Prefer the runner's existing finalization mechanism. A scheduler with retained job state and a completion dependency that fires for every terminal outcome can run the same delivery command. When the worker and Codex run on different hosts, relay the event through the project's durable orchestrator. A socket or path on the initiating host may be inaccessible to the worker.

For a systemd user service, [record-systemd-exit.sh](scripts/record-systemd-exit.sh) is an optional `ExecStopPost` adapter. It records the manager's invocation ID, result, exit code type and status even if the main process was killed. Supply an existing private directory unique to this attempt. Pass a receipt-aware delivery command as the remaining arguments. This service entry sends the event to an existing Codex daemon on the same host.

```ini
[Service]
ExecStopPost=-/absolute/path/record-systemd-exit.sh /run-output/attempt-01 /existing/python /absolute/path/experiment-wakeup/scripts/notify_thread.py --socket /existing/control.sock --thread RECEIVING_THREAD_ID --message-file /run-output/attempt-01/message.txt --receipt /run-output/attempt-01/delivery.json
```

Prepare the authorized message in advance with the sending chat's identity and the path to `exit.status`. Substitute actual absolute paths and verify the receiving host. The leading `-` preserves the workload's service result if notification fails. Its journal and delivery receipt expose that failure. Replaying the same event uses the same message and receipt. Use a fresh attempt directory for a new invocation. Where host loss is in scope, use an external scheduler or reconcile retained job state when the host returns. An on-host hook executes only while its manager is available.
