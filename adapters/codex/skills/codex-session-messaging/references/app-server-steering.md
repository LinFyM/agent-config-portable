# Existing app-server: read, steer and headless wakeup

Use this fallback when a native messaging tool cannot steer the active target, or a native thread lookup is unresolved. Verified with Codex CLI/app-server 0.155.1 on 2026-09-23: the target acknowledged a steer in the same still-running turn. This is version-scoped evidence, not a promise that every host exposes the same transport.

Official references: [Queue versus Steer](https://developers.openai.com/blog/mastering-codex-remote-for-engineering#2-learn-the-difference-between-queue-and-steer), [App-server protocol and turn/steer](https://learn.chatgpt.com/docs/app-server#steer-an-active-turn).

## Locate the existing server

On the target host, inspect `codex app-server daemon version`. It reports the running status, CLI/server versions and control `socketPath`. Do not start, restart or replace a server merely to send a message. Do not use an opaque desktop `hostId` as a socket or SSH address.

If schema details are uncertain, inspect this version with `codex app-server generate-json-schema --out <temporary-directory>`; this generates schemas without launching another model or server.

**The Unix control socket carries WebSocket frames with an HTTP Upgrade handshake. It is not JSONL.** JSONL belongs to the app-server stdio transport. Sending raw JSON lines to this socket, including through the byte-forwarding `codex app-server proxy`, does not provide a WebSocket client. Use an available WebSocket library; do not treat a transport mismatch as a missing messaging capability.

## Read-only discovery, then one explicit steer

Each connection sends `initialize`, waits for its response, then sends `initialized`. Identify the actual client honestly. Set `capabilities.experimentalApi: true` when using the paginated turn API below.

| Method | Minimal parameters | Purpose |
|---|---|---|
| `thread/read` | `threadId`, `includeTurns: false` | Verify name, cwd and status without full history |
| `thread/turns/list` | `threadId`, `limit: 1`, `itemsView: "summary"` | Read the latest turn and verify `inProgress` |
| `turn/steer` | `threadId`, `expectedTurnId`, `input: [{type: "text", text: ...}]` | Append authorized guidance to that active turn |

`expectedTurnId` is a required race check. If the turn changes or becomes idle, refresh the state and choose the appropriate operation; do not silently send to a different turn. Steer does not accept model, cwd, sandbox or output-schema overrides. It does not create a new turn or automatically stop previously launched commands.

The following example uses the already-installed Python `websocket-client` package. Pick an existing runtime containing it; this example does not require installing it globally. Supply the socket reported by the daemon, the verified target UUID and active turn UUID, and a UTF-8 file containing the authorized message. The message must start with `由agent发送：` and include the verified sending chat's UUID (`threadId`) and its `hostId` when known on the first line, as specified in SKILL.md. A task name alone is insufficient; verify the sender fields before running this example, whose prefix check does not validate their identity. For a read-only check, execute only through the `thread/read` / `thread/turns/list` calls and omit the send block.

```bash
python - /actual/control.sock THREAD_UUID ACTIVE_TURN_UUID /absolute/message.txt <<'PY'
import json
import socket
import sys
import time
from pathlib import Path
import websocket

socket_path, thread_id, expected_turn_id, message_path = sys.argv[1:]
message = Path(message_path).read_text(encoding="utf-8")
if not message.strip():
    raise SystemExit("Empty message; nothing sent")
if not message.startswith("由agent发送："):
    raise SystemExit("Missing agent sender prefix; nothing sent")

transport = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
transport.settimeout(10)
transport.connect(socket_path)
ws = websocket.create_connection(
    "ws://localhost", socket=transport, suppress_origin=True, timeout=10
)

def rpc(request_id, method, params):
    ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
    deadline = time.monotonic() + 30
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"No response for {method}; do not blindly resend")
        ws.settimeout(min(10, remaining))
        response = json.loads(ws.recv())
        if response.get("id") == request_id:
            if "error" in response:
                raise RuntimeError(json.dumps(response["error"]))
            return response["result"]

try:
    rpc(1, "initialize", {
        "clientInfo": {"name": "codex_session_messaging", "version": "0.1.0"},
        "capabilities": {"experimentalApi": True},
    })
    ws.send(json.dumps({"method": "initialized", "params": {}}))
    thread = rpc(2, "thread/read", {
        "threadId": thread_id, "includeTurns": False,
    })["thread"]
    print(json.dumps({k: thread.get(k) for k in ("id", "name", "cwd", "status")}))
    turns = rpc(3, "thread/turns/list", {
        "threadId": thread_id, "limit": 1, "itemsView": "summary",
    })["data"]
    if not turns or turns[0]["id"] != expected_turn_id or turns[0]["status"] != "inProgress":
        raise SystemExit("Active turn changed; no message sent")

    # This block sends the authorized message exactly once.
    receipt = rpc(4, "turn/steer", {
        "threadId": thread_id,
        "expectedTurnId": expected_turn_id,
        "input": [{"type": "text", "text": message}],
    })
    print(json.dumps({"accepted": receipt, "threadId": thread_id}))
finally:
    ws.close()
PY
```

The receive timeout is a bounded transport wait, not proof that a sent request was rejected. Do not automatically retry after a timeout or disconnect. Inspect the target's recent history first. An accepted `turnId` proves server acceptance; confirm the corresponding same-turn reply or behavior before claiming the model acted on it. A matched message may take time to appear while an existing tool is finishing.

Use Steer by default for an active recipient. Use Queue only when the user explicitly wants processing after the current turn. Native thread-read failures are separate from message-delivery failures: preserve the actual error or bounded timeout and reuse a verified server connection instead of repeatedly rediscovering the recipient.

<a id="headless-wakeup"></a>
## Headless wakeup

Codex 0.160.0 was tested on 2026-10-09 with a Desktop-origin paginated thread whose page was never opened. A loaded thread processed CLI Queue normally; a `notLoaded` thread persisted the queued entry without starting a turn. Calling `thread/resume` on that existing thread, without configuration overrides, triggered the queued turn and a real reply in about 11 seconds. `thread/queue/start` on an unloaded thread was explicitly rejected with `resume the thread before starting a queued message`. Queue-only acceptance is therefore insufficient for autonomous completion/failure callbacks in this environment.

Use the target host's **existing** daemon and version schemas; do not restart it, launch `codex exec resume`, create another model/session, or edit the database to simulate delivery. The relevant 0.160.0 experimental methods are:

| Method | Minimal parameters | Evidence |
|---|---|---|
| `thread/resume` | `threadId`, `excludeTurns: true` | Loads/subscribes the original thread; omit every settings override |
| `turn/start` | `threadId`, unique `clientUserMessageId`, text `input` | Starts an idle existing thread; returned turn is acceptance, not proof of model output |
| `thread/queue/list` | `threadId` | Shows which accepted submissions remain pending |
| `thread/queue/start` | `threadId`, own `queuedSubmissionId` | Starts that still-pending submission on a loaded, idle thread |

For new messages, resume the original thread first, then Steer its verified active turn or directly `turn/start` when idle. Do not queue ordinary callbacks and wait for a page visit. Queue remains appropriate only for an explicitly requested delay or an already-accepted entry: an idle loaded thread may drain it automatically, so inspect that entry once before explicit start and never add it again. An explicit rejection caused by a turn-state or automatic-drain race permits a fresh state check, not a blind resend after an ambiguous timeout.

The canonical helper [notify_thread.py](../scripts/notify_thread.py) implements this event path using the existing `websocket-client` runtime. It resumes without overrides, Steers an active target or directly starts an idle target, verifies matching model activity for a new turn, and saves a structured receipt. Only recovery of a previously accepted Queue entry uses Queue APIs. It never installs dependencies or starts a server. Pick an existing Python containing `websocket`; a missing library does not authorize a global installation.

```bash
/existing/python /absolute/skill/scripts/notify_thread.py \
  --socket /actual/app-server-control.sock \
  --thread VERIFIED_THREAD_UUID \
  --message-file /absolute/authorized-message.txt \
  --receipt /absolute/task-owned/delivery.json
```

For a detached batch whose durable parent already emits a terminal tmux event, the helper accepts `--wait-channel CHANNEL --exit-file /absolute/batch_exit_code`. The parent writes the exit file before signaling. A preexisting exit file covers completion before registration. Use [experiment-wakeup](../../experiment-wakeup/SKILL.md) to select the event owner, cover abnormal exits and reconcile a recipient handoff.

The receipt distinguishes `started`, `steered`, recovered `queued` and `processing_verified`. A Steer receipt confirms acceptance and does not claim the model has acted. The helper associates the accepted new turn, client ID or exact input body with output/tool activity from that same turn before claiming processing. It uses one bounded subscription wait and a targeted history fallback rather than periodic progress queries. Reusing the same receipt never sends an accepted message again; an ambiguous mutation remains `delivery_unknown` and requires inspection before retry.

When repairing a stalled accepted callback, load the original target and verify the **existing** message; do not replace it with a new message. Validation should include an unloaded target whose page is never opened and actual matching model output, plus preservation of that thread's original model, reasoning effort and working directory. The helper's CPU regressions are in `tests/test_notify_thread.py`; they cover unloaded resume/direct start, active Steer, accepted-message recovery, state races and timeout/dedup behavior. A test-message run needs authorization and an isolated, side-effect-free recipient; normal sends need no extra probe message.

The first production whole-batch exit using this helper was verified on 2026-10-09: the existing idle session accepted direct start 0.434 seconds after the batch finished and emitted actual agent activity at 2.715 seconds. The receipt recorded no settings overrides and retained model, reasoning effort, cwd, approval policy and service tier. Treat this as evidence for that installed daemon and event, not a permanent timing guarantee; verify each delivery through its own receipt.
