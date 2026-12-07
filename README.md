# Multi-Agent Global Config & Cross-Agent Bridge (Portable)

Single-source-of-truth (SSOT) global instructions (`AGENTS.md`), curated cross-agent skills, platform adapters (**Codex**, **Antigravity**, **OpenCode**), and the local bidirectional **agent-bridge** messaging & workspace-awareness toolkit.

Last synchronized: **2026-12-07**.

## Repository Layout

- `shared/AGENTS.md`: Portable global instructions shared across Codex, Antigravity, and OpenCode, including self-maintaining per-project session rosters (`agent-bridge roster`), workspace awareness (`agent-bridge board`), unified cross-session messaging, and autonomous lifecycle hygiene. Locally, you can maintain a single `local/AGENTS.md` with private machine details wrapped in `<!-- local-only:start -->` ... `<!-- local-only:end -->`; all three agents point directly to that single file (zero build step on edits), and `export_portable.py` strips the local-only block automatically when exporting.
- `shared/skills/`: 30 curated, agent-neutral skills (all under Antigravity's 24 KB limit, with skill-relative script paths). Includes `cross-agent-messaging` (unified Codex / Antigravity / OpenCode messaging, clean paginated history reading, role takeover protocol, roster, and workspace board) and `experiment-wakeup` (with bundled `scripts/notify_thread.py` for legacy Codex queue finalizers).
- `adapters/codex/`: 10 Codex/OpenAI/MCP-specific skills (`dispatching-parallel-agents` for within-session Codex subagents, `codex-persistent-terminal`, `gh-codex-cloud-review`, `chatgpt-apps`, `chatgpt-share-extractor`, `transcribe`, `hf-mcp`, `hugging-face-jobs`, `hugging-face-model-trainer`, `screenshot`), sanitized `config.template.toml`, and `hooks.template.json`. (`codex-session-messaging` is retired as a skill and superseded by `cross-agent-messaging`.)
- `adapters/antigravity/`: Templates for `skills.json` (excluding `playwright` in favor of Antigravity's native `browser` subagent), `hooks.json` (`SessionStart` workspace awareness), and the `agent-bridge` Sidecar (`sidecar.template.json`).
- `adapters/opencode/`: OpenCode setup guide for binding `AGENTS.md` and `opencode.jsonc` `skills` without duplicate discovery.
- `agent-bridge/`: Local bidirectional Antigravity ↔ Codex messaging CLI, official Antigravity Sidecar Unix-socket server (`0600` + `SO_PEERCRED`), shared workspace board (git common-dir / worktree-aware advisory file claims + concurrent peer discovery), low-latency metadata-only `SessionStart` / `UserPromptSubmit` hooks, and unit tests.
- `scripts/install_local.py`: Idempotent local installer (`sync-agent-config`) with preflight checks, crash-safe timestamped backups, and `--rollback`.
- `scripts/export_portable.py`: Whitelist exporter with automatic `<!-- local-only:start/end -->` stripping and redacted leak scanner.
- `.codex/`: Backward-compatible legacy snapshot entrypoints (`AGENTS.md`, `config.template.toml`, and preserved `.codex/skills/.system/` reference snapshots).

## Local Machine Separation (Excluded From Public Repo)

Machine-specific hosts, SSH aliases, proxy ports, filesystem quotas, private account paths, live `config.toml` / `config.json` / `opencode.jsonc`, credentials, OAuth tokens, conversation histories, receipts, `board.json`, and private-host skills remain strictly local (under gitignored `local/` in a private checkout) and are excluded from this repository.

## Setup on a New Machine

1. Clone this repository to your local tools directory (e.g., `~/tools/agent-config`).
2. Optionally copy `shared/AGENTS.md` to `local/AGENTS.md` and add a `<!-- local-only:start --> ... <!-- local-only:end -->` section for machine-specific host/storage/proxy facts, plus any private skills under `local/skills/`.
3. Preview and wire Codex, Antigravity, and OpenCode directly to your single `AGENTS.md` and skill roots:

```bash
python3 scripts/install_local.py --config-root "$(pwd)" --bridge-root "$(pwd)/agent-bridge" --dry-run
python3 scripts/install_local.py --config-root "$(pwd)" --bridge-root "$(pwd)/agent-bridge"
```

4. Symlink `agent-bridge/agent-bridge` onto `PATH` (e.g. `~/.local/bin/agent-bridge`), enable the Antigravity Sidecar from `adapters/antigravity/sidecar.template.json` in `~/.gemini/config/config.json`, and enable Codex hooks from `adapters/codex/hooks.template.json`.
5. To revert any local sync:

```bash
python3 scripts/install_local.py --rollback ~/.local/state/agent-config/backups/<timestamp>
```
