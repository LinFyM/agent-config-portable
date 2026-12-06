#!/usr/bin/env python3
"""Whitelist-based sanitized exporter from local SSOT agent-config + agent-bridge to a portable repo.

Always scans every exported text file for generic secret patterns plus any machine-private rules
loaded from local/export_rules.json (kept gitignored and never exported).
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

GENERIC_SECRET_PATTERNS = [
    (r"sk-[A-Za-z0-9]{20,}", "API key-like token"),
    (r"ghp_[A-Za-z0-9]{20,}", "GitHub PAT"),
    (r"AIza[0-9A-Za-z\-_]{30,}", "Google API key"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key material"),
    (r"ANTIGRAVITY_CSRF_TOKEN\s*=\s*['\"]?[A-Za-z0-9_-]{16,}", "hardcoded CSRF token"),
]

BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf", ".ico",
    ".woff", ".woff2", ".ttf", ".zip", ".tgz", ".gz", ".pyc",
}


def load_local_rules(config_root: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    patterns = list(GENERIC_SECRET_PATTERNS)
    replacements: list[tuple[str, str]] = []
    rules_path = config_root / "local" / "export_rules.json"
    if rules_path.is_file():
        data = json.loads(rules_path.read_text(encoding="utf-8"))
        for pat, reason in data.get("forbidden_patterns", []):
            patterns.append((str(pat), str(reason)))
        for old, new in data.get("replacements", []):
            replacements.append((str(old), str(new)))
    return patterns, replacements


def _copy_tree_clean(src: Path, dst: Path) -> None:
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        else:
            shutil.rmtree(dst)
    shutil.copytree(
        src,
        dst,
        symlinks=False,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", "*.bak", "*.partial", ".git"),
    )


def _generalize_text_file(path: Path, replacements: list[tuple[str, str]]) -> None:
    if path.suffix.lower() in BINARY_SUFFIXES or not replacements:
        return
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return
    updated = text
    for old, new in replacements:
        updated = updated.replace(old, new)
    if updated != text:
        path.write_text(updated, encoding="utf-8")


def scan_directory_for_leaks(target_dir: Path, config_root: Path | None = None) -> list[dict]:
    patterns, _ = load_local_rules(config_root or REPO_ROOT)
    findings: list[dict] = []
    compiled = [(re.compile(pat), reason) for pat, reason in patterns]
    for fp in sorted(target_dir.rglob("*")):
        if not fp.is_file() or ".git" in fp.parts:
            continue
        if fp.suffix.lower() in BINARY_SUFFIXES:
            continue
        try:
            content = fp.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(content.splitlines(), 1):
            for rx, reason in compiled:
                m = rx.search(line)
                if m:
                    findings.append(
                        {
                            "file": str(fp.relative_to(target_dir)),
                            "line": lineno,
                            "reason": reason,
                        }
                    )
    return findings


def export_portable(
    config_root: Path,
    bridge_root: Path,
    dest_dir: Path,
    keep_existing_codex_system: bool = True,
) -> dict:
    _, replacements = load_local_rules(config_root)
    dest_dir.mkdir(parents=True, exist_ok=True)

    saved_system: Path | None = None
    existing_system = dest_dir / ".codex" / "skills" / ".system"
    tmp_hold = dest_dir.parent / f".tmp-system-hold-{os.getpid()}"
    if keep_existing_codex_system and existing_system.is_dir():
        if tmp_hold.exists():
            shutil.rmtree(tmp_hold)
        shutil.copytree(existing_system, tmp_hold, symlinks=False)
        saved_system = tmp_hold

    for managed in ("shared", "adapters", "agent-bridge", "scripts", ".codex", "README.md"):
        target = dest_dir / managed
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)

    _copy_tree_clean(config_root / "shared", dest_dir / "shared")
    _copy_tree_clean(config_root / "adapters", dest_dir / "adapters")

    ab_dst = dest_dir / "agent-bridge"
    ab_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bridge_root / "agent-bridge", ab_dst / "agent-bridge")
    shutil.copy2(bridge_root / "README.md", ab_dst / "README.md")
    for sub in ("bridge", "hooks", "tests", "skill"):
        if (bridge_root / sub).is_dir():
            _copy_tree_clean(bridge_root / sub, ab_dst / sub)

    (dest_dir / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(config_root / "scripts" / "install_local.py", dest_dir / "scripts" / "install_local.py")
    shutil.copy2(config_root / "scripts" / "export_portable.py", dest_dir / "scripts" / "export_portable.py")

    (dest_dir / ".codex").mkdir(parents=True, exist_ok=True)
    shutil.copy2(config_root / "shared" / "AGENTS.md", dest_dir / ".codex" / "AGENTS.md")
    shutil.copy2(config_root / "adapters" / "codex" / "config.template.toml", dest_dir / ".codex" / "config.template.toml")
    if saved_system is not None:
        _copy_tree_clean(saved_system, dest_dir / ".codex" / "skills" / ".system")
        shutil.rmtree(saved_system)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    portable_readme = (config_root / "README.md").read_text(encoding="utf-8").replace("{{SYNC_DATE}}", today)
    (dest_dir / "README.md").write_text(portable_readme, encoding="utf-8")

    for root_name in ("agent-bridge", "scripts", "adapters", "shared", ".codex"):
        base = dest_dir / root_name
        if not base.exists():
            continue
        for fp in base.rglob("*"):
            if fp.is_file() and ".codex/skills/.system" not in fp.as_posix():
                _generalize_text_file(fp, replacements)
    _generalize_text_file(dest_dir / "README.md", replacements)

    leaks = [
        item
        for item in scan_directory_for_leaks(dest_dir, config_root=config_root)
        if not item["file"].startswith(".codex/skills/.system/")
    ]
    if leaks:
        raise RuntimeError(
            "Portable export blocked due to private/secret pattern matches:\n"
            + json.dumps(leaks[:30], ensure_ascii=False, indent=2)
        )

    file_count = sum(1 for p in dest_dir.rglob("*") if p.is_file() and ".git" not in p.parts)
    return {"ok": True, "dest_dir": str(dest_dir), "exported_files": file_count, "leaks": 0}


def main(argv: list[str] | None = None) -> int:
    default_bridge = REPO_ROOT.parent / "agent-bridge"
    if not default_bridge.is_dir():
        default_bridge = REPO_ROOT / "agent-bridge"
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config-root", type=Path, default=REPO_ROOT)
    p.add_argument("--bridge-root", type=Path, default=default_bridge)
    p.add_argument("--dest", type=Path, required=True, help="Target portable repository directory")
    p.add_argument("--no-keep-system", action="store_true")
    args = p.parse_args(argv)
    res = export_portable(
        args.config_root,
        args.bridge_root,
        args.dest,
        keep_existing_codex_system=not args.no_keep_system,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
