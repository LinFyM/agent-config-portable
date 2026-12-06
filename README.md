# Multi-Agent Global Config & Cross-Agent Bridge (Portable)

Single-source-of-truth (SSOT) global instructions (`AGENTS.md`), curated cross-agent skills, platform adapters (**Codex**, **Antigravity**, **OpenCode**), and the local bidirectional **agent-bridge** messaging & workspace-awareness toolkit.

Last synchronized: **2026-12-06**.

## Repository Layout

- `shared/AGENTS.md`: Portable global instructions shared across Codex, Antigravity, and OpenCode, including default multi-agent workspace awareness (`agent-bridge board` / `peers`) and cross-agent delegation/discussion rules.
- `shared/skills/`: Curated, agent-neutral skills (all under Antigravity's 24 KB limit, with skill-relative script paths and clear negative triggers). Includes `cross-agent-messaging`.
- `adapters/codex/`: Codex-only addendum (`AGENTS.codex.md`), Codex/OpenAI product-specific skills (`codex-session-messaging`, `codex-persistent-terminal`, `gh-codex-cloud-review`, `chatgpt-apps`, `chatgpt-share-extractor`, `transcribe`), and sanitized `config.template.toml`.
- `adapters/antigravity/`: Antigravity-only addendum (`AGENTS.antigravity.md` clarifying native `browser`, Google Workspace plugins, `scientific-literature`, and internal subagents), plus templates for `skills.json`, `hooks.json` (`SessionStart` workspace awareness), and the `agent-bridge` Sidecar (`sidecar.template.json`).
- `adapters/opencode/`: OpenCode setup guide for binding `AGENTS.md` and `opencode.jsonc` `skills` without duplicate discovery.
- `agent-bridge/`: Local bidirectional Antigravity ↔ Codex messaging CLI, official Antigravity Sidecar Unix-socket server (`0600` + `SO_PEERCRED`), shared workspace board (git common-dir / worktree-aware advisory file claims + concurrent peer discovery), low-latency metadata-only `SessionStart` / `UserPromptSubmit` hooks, and full unit tests.
- `scripts/install_local.py`: Idempotent local installer (`sync-agent-config`) with automatic timestamped backups and `--rollback`.
- `scripts/export_portable.py`: Whitelist exporter with mandatory privacy/secret scanner.
- `.codex/`: Backward-compatible legacy snapshot entrypoints (`AGENTS.md`, `config.template.toml`, and preserved `.codex/skills/.system/` reference snapshots).

## Local Machine Separation (Excluded From Public Repo)

Machine-specific hosts, SSH aliases, proxy ports, filesystem quotas, private account paths, live `config.toml` / `config.json` / `opencode.jsonc`, credentials, OAuth tokens, conversation histories, receipts, `board.json`, and private-host skills remain strictly local (under gitignored `local/` in a private checkout) and are excluded from this repository.

## Setup on a New Machine

1. Clone this repository to your local tools directory (e.g., `~/tools/agent-config`).
2. Optionally create `local/AGENTS.local.md` for machine-specific host/storage/proxy facts and `local/skills/` for machine-local skills.
3. Run a dry-run preview, then apply:

```bash
python3 scripts/install_local.py --config-root "$(pwd)" --bridge-root "$(pwd)/agent-bridge" --dry-run
python3 scripts/install_local.py --config-root "$(pwd)" --bridge-root "$(pwd)/agent-bridge"
```

4. Register `agent-bridge` on your `PATH` (e.g., symlink `agent-bridge/agent-bridge` to `~/.local/bin/agent-bridge`) and enable the Antigravity Sidecar from `adapters/antigravity/sidecar.template.json` in `~/.gemini/config/config.json`.
5. On Codex (`>= 0.166.0`), register `agent-bridge/hooks/codex_awareness_hook.py` under Codex hooks (`SessionStart` / `UserPromptSubmit`) for automatic workspace awareness.
6. To revert any local sync:

```bash
python3 scripts/install_local.py --rollback ~/.local/state/agent-config/backups/<timestamp>
```
