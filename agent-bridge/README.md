# agent-bridge

Local bidirectional messaging, clean history reading, and workspace-awareness bridge across **Antigravity**, **Codex**, and **OpenCode** sessions on the same Linux host (local host).

## Architecture

- **CLI entrypoint**: `<AGENT_BRIDGE_DIR>/agent-bridge` (symlinked at `agent-bridge`).
- **Protocol (`bridge/protocol.py`, `agent_bridge_v1`)**:
  - Addresses: `codex:<uuid>` (`codex://threads/<uuid>`), `antigravity:<uuid>` (`conversation://<uuid>`), and `opencode:<session_id>` (`oc:<session_id>`).
  - Always generates canonical written-standard `由 Agent 发送：<Platform> (id: <session>, host: <host>) [msg: <id>] [reply_to: <id>]` framing (with backward-compatible parsing for legacy `由agent发送：` transcripts); message body is strictly payload text. Supports `--intent decision|fyi` (default `decision`; `fyi` appends `[intent: fyi / 无需回复]` and suppresses `[reply-via]`, recorded in `audit.jsonl`). Executable `[reply-via]` hints are disabled by default (`--include-reply-hint` opt-in).
  - Locked, atomic, idempotent receipts under `~/.local/state/agent-bridge/receipts/` binding `(operation, target/create_params, sender, body_sha256, in_reply_to)`.
  - Reply-chain tracking (`~/.local/state/agent-bridge/chain_state.json`, guarded by a blocking `shared_state_lock` and capped at `2000` rolling entries): correlates `chain_root`/`depth` across both 2-party replies and 3-party / role-takeover handoffs (`cross_party: true`); emits a non-blocking `high_frequency_warning` once per-pair sends reach `AGENT_BRIDGE_FREQ_WARN_THRESHOLD` (default `6`) within `AGENT_BRIDGE_FREQ_WARN_WINDOW` (default `3600`s) to prompt consolidation and `--intent fyi` usage. Hard strict 2-party pairing (`AGENT_BRIDGE_STRICT_PAIRING=1`), depth (`AGENT_BRIDGE_MAX_DEPTH`), TTL (`AGENT_BRIDGE_CHAIN_TTL`), and pair rate limits (`AGENT_BRIDGE_RATE_LIMIT`) remain disabled by default (`0`) and opt-in.
  - Metadata-only audit log (`~/.local/state/agent-bridge/audit.jsonl`, mode `0600`, auto-rotates at `10 MiB`): never logs full message body or tokens. Stale orphaned receipt `.lock` files (`> 24h`) and OpenCode run logs (`> 7d`) are pruned opportunistically.
- **OpenCode (`bridge/opencode_adapter.py`)**:
  - Read-only SQLite access (`mode=ro`, WAL-safe) to `~/.local/share/opencode/opencode.db` (`session_v2`, `session_message`, `session_part`) for `health`, `list`, `inspect`, `peers`, and `roster` archival reconciliation (`time_archived IS NULL`).
  - `send` and `start` invoke the official `opencode run` CLI with standardized `由 Agent 发送：...` framing, automatically preserving each existing session's `directory` (`cwd`), `model` (`provider/id#variant`), and `agent`, with detached async delivery (`--wait-reply` opt-in), locked receipts, and DB-backed `observed` / `processed` verification.
- **Antigravity → Codex (`bridge/codex_adapter.py`)**:
  - Discovers the running local Codex app-server daemon via `codex app-server daemon version` (never starts/replaces the daemon) and speaks official JSON-RPC over Unix WebSocket (`websocket-client`).
  - Preserves existing thread model, reasoning effort, approval policy, and `cwd` on `thread/resume` (no settings overrides).
  - Uses one canonical receipt per message ID. Codex's optional `--receipt` exposes that receipt at a local alias. A new thread's creation request is recorded before `thread/start`, and the new thread ID is saved before naming it or starting a turn.
  - **Automatic payload offloading for Codex compaction efficiency**: Because Codex's compaction retains `role: "user"` messages verbatim (`retained_context.user_messages`), any Codex `send` / `start` payload whose body exceeds `600` chars (configurable via `--offload-threshold` or `AGENT_BRIDGE_CODEX_OFFLOAD_CHARS`; opt out with `--inline` or `0`) is atomically saved (`0600`) to `~/.local/state/agent-bridge/messages/<msg_id>.md` (30-day retention by default) and delivered as a compact header + preview/summary (`--summary`) + file-path pointer so the recipient reads the full text via compactable tool output. `agent-bridge inspect --target codex:<id> --full` transparently expands validated offloaded message files back to their full text. Antigravity and OpenCode summarize history across compaction and keep payloads inline.
  - `--mode steer` requires an active turn. `--mode start` requires an idle turn. `auto` selects the current route and may retry it after an explicit rejection and a confirmed change in turn state.
  - `thread/start` creates the thread. `turn/start` or `turn/steer` accepts the message. An ordered history check matching the user input advances the receipt to `observed`. Only activity after the matching item advances it to `processed`.
- **Codex → Antigravity (`bridge/sidecar_server.py` + `bridge/antigravity_adapter.py`)**:
  - Hosted natively as an Antigravity Sidecar (`~/.gemini/config/sidecars/agent-bridge/sidecar.json`, enabled in `~/.gemini/config/config.json`, `restart_policy: "always"`).
  - Listens on `~/.local/state/agent-bridge/antigravity.sock` (`0600` inside `0700` dir) with exclusive single-instance lock (`antigravity.sock.lock`), Linux `SO_PEERCRED` same-UID verification, `1 MiB` frame cap, and deadlock-free `SIGTERM`/`SIGINT` shutdown.
  - Wraps official `agentapi send-message` and `ConversationService` (`ListConversations`, `GetConversation`, `CreateConversation`) without exposing `ANTIGRAVITY_CSRF_TOKEN`.
  - Receipt progression: `accepted` (`agentapi` exit 0) → `observed` (`[msg:<id>]` found in target `transcript.jsonl`) → `processed` (model/tool step strictly after that line).

## Checking a delivery & reading peer session history

Keep the original message ID with its receipt. Inspection checks evidence from the recipient without starting a turn, and `--full` returns clean, untruncated conversational turns (defaulting to reverse range `1:3`, with tool logs and internal thinking filtered out and consecutive pre-reply inputs merged into one turn) plus a `history` block (`from_latest_range`, `read_older_command`, `read_all_command`) for reading any earlier reverse range `--range X:Y`:

```bash
agent-bridge inspect --target "codex:${bridge_recipient_id}" --full
agent-bridge inspect --target "antigravity:${bridge_recipient_id}" --full --range 4:10
agent-bridge inspect --target "opencode:${bridge_recipient_id}" --full --all
agent-bridge inspect --target "codex:${bridge_recipient_id}" --message-id "$bridge_message_id"
```

For Codex, `--turns` sets the history window and `--full` includes message text in the output. A verification deadline can leave an accepted receipt awaiting evidence. A timeout during the original RPC can leave `delivery_unknown`; reusing the same ID checks the original session when its ID is known. For an ambiguous thread creation without a thread ID, reconcile with the app-server before making a new request. Legacy receipts that predate creation bindings can be used to locate the original thread.

## Active project session roster & workspace awareness

Every Git repository (keyed by Git common-dir across all worktrees) shares a self-maintaining active session roster and activity board in `~/.local/state/agent-bridge/board.json`.

```bash
agent-bridge roster register --cwd . --role 'Lead' --purpose 'Research planning and review' --alias 'coordinator'
agent-bridge roster show --cwd .
agent-bridge roster find --cwd . --query 'brainstorm'
agent-bridge roster prune --cwd .
agent-bridge roster unregister --cwd . --reason 'completed'
```

`roster show`, `roster find`, `roster register`, `roster prune`, `board show`, and `board claim` automatically reconcile live Codex (`thread/list archived=false`) and Antigravity (`GetConversation`) state: confirmed archived or deleted sessions are moved to `retired` and their stale file claims are automatically released. If a runtime endpoint is unreachable, reconciliation fails open with a warning rather than deleting entries.

Run `agent-bridge peers --cwd . --timeout 1` from a checkout to look up recent and active Codex and Antigravity sessions for that repository. Read any discovery warnings as unknown endpoint status. `board show --cwd .` combines reconciled project roster entries, peer discovery, claims, and recent notes. `--snapshot-only --brief` reads the local board and a fresh peer cache and prints a short metadata-only notice when another session has registered a role or relevant activity.

```bash
agent-bridge board claim --cwd . --task 'Update the bridge documentation' --file README.md
agent-bridge board note --cwd . --summary 'Updated the examples' --file README.md --evidence 'examples checked'
agent-bridge board release --cwd . --summary 'Documentation ready' --evidence 'examples checked'
```

Claims are advisory. Review `conflicts` before writing overlapping files in the same checkout. `sibling_worktree_overlaps` identifies work to coordinate at integration. Repeat `--file` for multiple paths. Renew an active claim with `claim` and release it when the task ends. Notes report the author's changes and evidence. The board uses the host-local `board.json` and `peer_cache.json` under the bridge state directory.

## Native workspace hooks

For Codex, merge these events into `hooks.json` under the active `CODEX_HOME`, normally `~/.codex`. Use `/hooks` to review and trust the two exact command definitions. `SessionStart` reads the snapshot at startup or resume. `UserPromptSubmit` refreshes it only when the workspace notice changes (or after `AGENT_BRIDGE_HOOK_RESEND_TTL`, default `3600` seconds), deduplicating unchanged turns via `~/.local/state/agent-bridge/hook_state.json`.

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "python3 -B /absolute/bridge/hooks/codex_awareness_hook.py", "timeout": 3}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 -B /absolute/bridge/hooks/codex_awareness_hook.py", "timeout": 3}]}]
  }
}
```

For Antigravity, merge a named entry into `~/.gemini/config/hooks.json` and start a fresh conversation to verify it.

```json
{
  "agent-bridge-awareness": {
    "SessionStart": [{"type": "command", "command": "python3 -B /absolute/bridge/hooks/session_start_awareness.py", "timeout": 3}]
  }
}
```

Both hooks read only the workspace snapshot and fresh peer cache and return an empty object for a workspace with no peer activity. Their notices contain fixed text, counts, and validated session addresses. Run `board show` when you need detailed claims or notes. Hooks provide awareness while `send` handles authorized delegation and discussion.

## Dependencies

- Python 3.12 runtime: `python3` (provides `websocket-client` for Codex WebSocket RPC).
- Running local Codex app-server daemon (`codex` CLI on PATH) and Antigravity Hub (`--enable_sidecars`, `agentapi` on PATH inside sidecar).

## Testing

Run unit & isolated socket tests on a compute or test host:

```bash
'test "$(hostname -s)" = <compute-host> && cd <AGENT_BRIDGE_DIR> && python3 -B -m unittest discover -s tests -v'
```

Verify live endpoints from a clean environment (simulating Codex without `ANTIGRAVITY_*` env vars) on the local host:

```bash
env -u ANTIGRAVITY_LS_ADDRESS -u ANTIGRAVITY_CSRF_TOKEN -u ANTIGRAVITY_CONVERSATION_ID agent-bridge health
```

## Rollback

Use Codex `/hooks` to disable the two awareness commands. Revert only the awareness entries and any dedicated link installed for them. For Antigravity, disable or revert the named awareness entry in its hook configuration. Verify each surface's hook list after rollback.

Disable the `agent-bridge` entry under `sidecars` using Antigravity's configuration. Use `~/.local/state/agent-bridge/backups/config.json.pre-agent-bridge.bak` to compare the bridge-specific change against the current configuration and preserve intervening edits. If the Hub needs a reload, coordinate it with active sessions. Check that the sidecar socket has stopped and that normal app access still works. Keep the historical receipts for reconciling earlier submissions.
