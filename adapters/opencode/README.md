# OpenCode Adapter Setup

OpenCode consumes the same canonical `AGENTS.md` and `shared/skills/` directory as Codex and Antigravity:

1. Symlink `~/.config/opencode/AGENTS.md` directly to the single canonical rules file (`local/AGENTS.md`, or `shared/AGENTS.md` on a fresh portable clone).
2. In `~/.config/opencode/opencode.jsonc`, set `"skills"` to the absolute shared skills path(s), keeping `"providers"` and `"mcp"` untouched:

```jsonc
{
  "skills": [
    "<AGENT_CONFIG_DIR>/shared/skills"
  ]
}
```

Choose either explicit `opencode.jsonc` `"skills"` paths **or** `~/.agents/skills` discovery — avoid registering the same skill name in both locations.
