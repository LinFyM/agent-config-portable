#!/usr/bin/env python3
"""Install and synchronize unified single-file AGENTS.md, skills, and hooks across Antigravity, Codex, and OpenCode.

Preserves runtime-native credentials, providers, MCP configs, and plugins. Always creates a
crash-safe timestamped rollback backup before mutating existing files or symlinks.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil


REPO_ROOT = Path(__file__).resolve().parent.parent
ANTIGRAVITY_RULE_MAX_BYTES = 24000
ANTIGRAVITY_EXCLUDED_SHARED_SKILLS = ["playwright"]


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.partial")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


class BackupRecorder:
    def __init__(self, backup_dir: Path, dry_run: bool = False):
        self.backup_dir = backup_dir
        self.dry_run = dry_run
        self.entries: list[dict] = []
        self._seen: set[str] = set()

    def record(self, target: Path) -> None:
        key = str(target)
        if key in self._seen:
            return
        self._seen.add(key)
        entry: dict = {"target": key}
        if target.is_symlink():
            entry["kind"] = "symlink"
            entry["link_target"] = os.readlink(target)
        elif target.is_file():
            entry["kind"] = "file"
            entry["mode"] = target.stat().st_mode & 0o777
            rel = f"files/{len(self.entries)}_{target.name}"
            entry["backup_rel"] = rel
            if not self.dry_run:
                dst = self.backup_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, dst)
        elif target.is_dir():
            entry["kind"] = "dir"
            rel = f"dirs/{len(self.entries)}_{target.name}"
            entry["backup_rel"] = rel
            if not self.dry_run:
                dst = self.backup_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(target, dst, symlinks=True)
        else:
            entry["kind"] = "absent"
        self.entries.append(entry)
        self.finalize()

    def finalize(self) -> None:
        if self.dry_run or not self.entries:
            return
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.backup_dir, 0o700)
        _atomic_write(
            self.backup_dir / "manifest.json",
            json.dumps({"created_utc": datetime.now(timezone.utc).isoformat(), "entries": self.entries}, indent=2) + "\n",
            mode=0o600,
        )


def rollback_from(backup_dir: Path) -> dict:
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Backup manifest not found: {manifest_path}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    restored = 0
    for entry in reversed(data.get("entries", [])):
        target = Path(entry["target"])
        kind = entry["kind"]
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        if kind == "symlink":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(entry["link_target"])
        elif kind == "file":
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup_dir / entry["backup_rel"], target)
            if "mode" in entry:
                os.chmod(target, entry["mode"])
        elif kind == "dir":
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(backup_dir / entry["backup_rel"], target, symlinks=True)
        restored += 1
    return {"ok": True, "restored": restored, "backup_dir": str(backup_dir)}


def resolve_canonical_agents_md(config_root: Path) -> tuple[Path, int]:
    """Use local/AGENTS.md when present (single local SSOT); fall back to shared/AGENTS.md on fresh clones."""
    local_file = config_root / "local" / "AGENTS.md"
    shared_file = config_root / "shared" / "AGENTS.md"
    chosen = local_file if local_file.is_file() else shared_file
    if not chosen.is_file():
        raise FileNotFoundError(f"Canonical AGENTS.md not found at {local_file} or {shared_file}")
    size = chosen.stat().st_size
    if size > ANTIGRAVITY_RULE_MAX_BYTES:
        raise RuntimeError(
            f"Canonical AGENTS.md ({size} bytes) exceeds Antigravity's {ANTIGRAVITY_RULE_MAX_BYTES}-byte per-file limit"
        )
    return chosen.resolve(), size


def _list_skill_dirs(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    out = []
    for p in sorted(directory.iterdir()):
        if p.name.startswith("."):
            continue
        if (p / "SKILL.md").is_file():
            out.append(p)
    return out


def _check_duplicate_skill_names(groups: list[tuple[str, list[Path]]]) -> None:
    seen: dict[str, str] = {}
    for label, paths in groups:
        for p in paths:
            if p.name in seen:
                raise RuntimeError(f"Duplicate skill name {p.name!r} in both {seen[p.name]} and {label}")
            seen[p.name] = label


def sync_antigravity(
    home: Path,
    config_root: Path,
    bridge_root: Path,
    canonical_agents: Path,
    backup: BackupRecorder,
    dry_run: bool = False,
) -> dict:
    gemini_cfg = home / ".gemini" / "config"
    shared_skills_dir = config_root / "shared" / "skills"
    local_skills_dir = config_root / "local" / "skills"

    shared_skills = [p for p in _list_skill_dirs(shared_skills_dir) if p.name not in ANTIGRAVITY_EXCLUDED_SHARED_SKILLS]
    local_skills = _list_skill_dirs(local_skills_dir)
    _check_duplicate_skill_names([("shared/skills", shared_skills), ("local/skills", local_skills)])

    # 1. ~/.gemini/config/AGENTS.md directly inlines the single canonical AGENTS.md live on every turn
    agy_agents_path = gemini_cfg / "AGENTS.md"
    agy_agents_content = f"@[Global AGENTS Instructions]({canonical_agents})\n"

    # 2. ~/.gemini/config/skills.json (absolute paths required by Antigravity manifest discovery)
    skills_manifest_path = gemini_cfg / "skills.json"
    entries = [
        {
            "path": str(shared_skills_dir.resolve()),
            "exclude": list(ANTIGRAVITY_EXCLUDED_SHARED_SKILLS),
        }
    ]
    if local_skills:
        entries.append({"path": str(local_skills_dir.resolve())})
    skills_manifest = {
        "entries": entries,
    }

    # 3. ~/.gemini/config/hooks.json (preserve any other user-defined hooks)
    hooks_path = gemini_cfg / "hooks.json"
    existing_hooks: dict = {}
    if hooks_path.is_file():
        existing_hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    hook_cmd = str((bridge_root / "hooks" / "session_start_awareness.py").resolve())
    existing_hooks["agent-bridge-awareness"] = {
        "SessionStart": [
            {
                "type": "command",
                "command": hook_cmd,
                "timeout": 3,
            }
        ]
    }

    backup.record(agy_agents_path)
    backup.record(skills_manifest_path)
    backup.record(hooks_path)

    if not dry_run:
        _atomic_write(agy_agents_path, agy_agents_content)
        _atomic_write(skills_manifest_path, json.dumps(skills_manifest, ensure_ascii=False, indent=2) + "\n")
        _atomic_write(hooks_path, json.dumps(existing_hooks, ensure_ascii=False, indent=2) + "\n")

    return {
        "agents_md": str(agy_agents_path),
        "agents_source": str(canonical_agents),
        "skills_json": str(skills_manifest_path),
        "hooks_json": str(hooks_path),
        "shared_skills_count": len(shared_skills),
        "local_skills_count": len(local_skills),
        "excluded_shared_skills": list(ANTIGRAVITY_EXCLUDED_SHARED_SKILLS),
    }


def sync_codex(
    home: Path,
    config_root: Path,
    canonical_agents: Path,
    backup: BackupRecorder,
    dry_run: bool = False,
) -> dict:
    codex_dir = home / ".codex"
    codex_agents = codex_dir / "AGENTS.md"
    codex_skills = codex_dir / "skills"

    shared_skills = _list_skill_dirs(config_root / "shared" / "skills")
    codex_only_skills = _list_skill_dirs(config_root / "adapters" / "codex" / "skills")
    local_skills = _list_skill_dirs(config_root / "local" / "skills")
    _check_duplicate_skill_names(
        [
            ("shared/skills", shared_skills),
            ("adapters/codex/skills", codex_only_skills),
            ("local/skills", local_skills),
        ]
    )

    desired: dict[str, Path] = {}
    for p in (*shared_skills, *codex_only_skills, *local_skills):
        desired[p.name] = p.resolve()

    backup.record(codex_agents)
    if not dry_run:
        codex_dir.mkdir(parents=True, exist_ok=True)
        if codex_agents.is_symlink() or codex_agents.is_file():
            codex_agents.unlink()
        codex_agents.symlink_to(canonical_agents)

    linked = []
    pruned_retired = []
    config_root_resolved = config_root.resolve()
    if not dry_run:
        codex_skills.mkdir(parents=True, exist_ok=True)

    # Remove retired skill symlinks that previously pointed into config_root.
    if codex_skills.is_dir():
        for existing in sorted(codex_skills.iterdir()):
            if existing.name.startswith(".") or existing.name in desired:
                continue
            if existing.is_symlink():
                raw_target = os.readlink(existing)
                try:
                    resolved = Path(raw_target).resolve()
                except OSError:
                    resolved = Path(raw_target)
                if str(resolved).startswith(str(config_root_resolved) + os.sep):
                    backup.record(existing)
                    if not dry_run:
                        existing.unlink()
                    pruned_retired.append(existing.name)

    for name, target_dir in sorted(desired.items()):
        dst = codex_skills / name
        if dst.is_symlink() and dst.resolve() == target_dir:
            linked.append(name)
            continue
        backup.record(dst)
        if not dry_run:
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
            elif dst.is_dir():
                shutil.rmtree(dst)
            dst.symlink_to(target_dir)
        linked.append(name)

    # Skill-free compat shim for existing systemd/relay scripts still calling legacy notify_thread.py path.
    # No SKILL.md is placed here so Codex does not load codex-session-messaging as a skill.
    # Retirement event: remove once no active project var/runs/*/relay.sh references this legacy path.
    notify_src = (config_root / "shared" / "skills" / "experiment-wakeup" / "scripts" / "notify_thread.py").resolve()
    legacy_notify_dst = codex_skills / "codex-session-messaging" / "scripts" / "notify_thread.py"
    compat_notify_installed = False
    if notify_src.is_file():
        if not (legacy_notify_dst.is_symlink() and legacy_notify_dst.resolve() == notify_src):
            legacy_dir = codex_skills / "codex-session-messaging"
            if legacy_dir.is_symlink():
                backup.record(legacy_dir)
                if not dry_run:
                    legacy_dir.unlink()
            elif not legacy_dir.exists():
                backup.record(legacy_dir)
            backup.record(legacy_notify_dst)
            if not dry_run:
                legacy_notify_dst.parent.mkdir(parents=True, exist_ok=True)
                if legacy_notify_dst.is_symlink() or legacy_notify_dst.is_file():
                    legacy_notify_dst.unlink()
                legacy_notify_dst.symlink_to(notify_src)
        compat_notify_installed = True

    return {
        "agents_md": str(codex_agents),
        "agents_target": str(canonical_agents),
        "skills_dir": str(codex_skills),
        "linked_skills_count": len(linked),
        "pruned_retired_skills": pruned_retired,
        "legacy_notify_compat": compat_notify_installed,
        "system_preserved": (codex_skills / ".system").exists(),
    }


def _strip_jsonc_comments(raw: str) -> str:
    out = []
    in_str = False
    esc = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and raw[i + 1] == "/":
                while i < n and raw[i] != "\n":
                    i += 1
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def sync_opencode(
    home: Path,
    config_root: Path,
    canonical_agents: Path,
    backup: BackupRecorder,
    dry_run: bool = False,
) -> dict:
    oc_dir = home / ".config" / "opencode"
    if not oc_dir.exists() and not dry_run:
        return {"skipped": True, "reason": f"{oc_dir} not found"}

    oc_agents = oc_dir / "AGENTS.md"
    oc_cfg = oc_dir / "opencode.jsonc"

    desired_skill_paths = [str((config_root / "shared" / "skills").resolve())]
    if _list_skill_dirs(config_root / "local" / "skills"):
        desired_skill_paths.append(str((config_root / "local" / "skills").resolve()))

    backup.record(oc_agents)
    if not dry_run:
        oc_dir.mkdir(parents=True, exist_ok=True)
        if oc_agents.is_symlink() or oc_agents.is_file():
            oc_agents.unlink()
        oc_agents.symlink_to(canonical_agents)

    cfg_updated = False
    if oc_cfg.is_file():
        orig_mode = oc_cfg.stat().st_mode & 0o777
        raw = oc_cfg.read_text(encoding="utf-8")
        parsed = json.loads(_strip_jsonc_comments(raw))
        parsed["skills"] = desired_skill_paths
        backup.record(oc_cfg)
        if not dry_run:
            _atomic_write(oc_cfg, json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", mode=orig_mode)
        cfg_updated = True

    return {
        "agents_md": str(oc_agents),
        "agents_target": str(canonical_agents),
        "opencode_jsonc": str(oc_cfg),
        "opencode_jsonc_updated": cfg_updated,
        "skills": desired_skill_paths,
    }


def main(argv: list[str] | None = None) -> int:
    default_bridge = REPO_ROOT.parent / "agent-bridge"
    if not default_bridge.is_dir():
        default_bridge = REPO_ROOT / "agent-bridge"
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config-root", type=Path, default=REPO_ROOT)
    p.add_argument("--bridge-root", type=Path, default=default_bridge)
    p.add_argument("--home", type=Path, default=Path.home())
    p.add_argument(
        "--targets",
        nargs="+",
        choices=("all", "antigravity", "codex", "opencode"),
        default=["all"],
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--rollback", type=Path, help="Restore configs from a previous backup directory")
    args = p.parse_args(argv)

    if args.rollback:
        res = rollback_from(args.rollback)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    targets = set(args.targets)
    if "all" in targets:
        targets = {"antigravity", "codex", "opencode"}

    # Preflight parse checks BEFORE mutating any target so malformed configs fail cleanly with zero side effects.
    if "antigravity" in targets:
        hooks_path = args.home / ".gemini" / "config" / "hooks.json"
        if hooks_path.is_file():
            json.loads(hooks_path.read_text(encoding="utf-8"))
    if "opencode" in targets:
        oc_cfg = args.home / ".config" / "opencode" / "opencode.jsonc"
        if oc_cfg.is_file():
            json.loads(_strip_jsonc_comments(oc_cfg.read_text(encoding="utf-8")))

    canonical_agents, agents_bytes = resolve_canonical_agents_md(args.config_root)

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = args.home / ".local" / "state" / "agent-config" / "backups" / ts
    backup = BackupRecorder(backup_dir, dry_run=args.dry_run)

    summary: dict = {
        "ok": True,
        "dry_run": args.dry_run,
        "config_root": str(args.config_root.resolve()),
        "canonical_agents_md": str(canonical_agents),
        "canonical_agents_bytes": agents_bytes,
    }

    try:
        if "antigravity" in targets:
            summary["antigravity"] = sync_antigravity(
                args.home, args.config_root, args.bridge_root, canonical_agents, backup, dry_run=args.dry_run
            )
        if "codex" in targets:
            summary["codex"] = sync_codex(
                args.home, args.config_root, canonical_agents, backup, dry_run=args.dry_run
            )
        if "opencode" in targets:
            summary["opencode"] = sync_opencode(
                args.home, args.config_root, canonical_agents, backup, dry_run=args.dry_run
            )
    finally:
        backup.finalize()
    if not args.dry_run and backup.entries:
        summary["backup_dir"] = str(backup_dir)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
