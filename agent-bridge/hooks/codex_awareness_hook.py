#!/usr/bin/env python3
"""Codex SessionStart / UserPromptSubmit hook: fast snapshot-only, deduplicated peer awareness notice."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge import board
from bridge import protocol

DEFAULT_HOOK_RESEND_TTL = 3600  # seconds; 0 means resend only on change or SessionStart
HOOK_STATE_RETENTION = 7 * 86400


def _hook_state_path() -> Path:
    return protocol.state_dir() / "hook_state.json"


def _resend_ttl() -> int:
    raw = os.environ.get("AGENT_BRIDGE_HOOK_RESEND_TTL", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_HOOK_RESEND_TTL


def _read_hook_state(path: Path) -> dict:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                return data
    except Exception:
        pass
    return {"sessions": {}}


def _record_hook_state(path: Path, session_id: str, repo_id: str, digest: str | None, now: float) -> None:
    try:
        with protocol.shared_state_lock(path, timeout=0.5):
            data = _read_hook_state(path)
            sessions: dict = data.setdefault("sessions", {})
            cutoff = now - HOOK_STATE_RETENTION
            for sid in [k for k, v in sessions.items() if float((v or {}).get("emitted_ts", 0)) < cutoff]:
                del sessions[sid]
            if digest:
                sessions[session_id] = {
                    "repo_id": repo_id,
                    "notice_sha256": digest,
                    "emitted_ts": now,
                }
            else:
                sessions.pop(session_id, None)
            protocol.atomic_write_json(path, data)
    except Exception:
        # Fail open: hook state bookkeeping must never block or break prompt delivery.
        pass


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    cwd = payload.get("cwd") or os.getcwd()
    session_id = payload.get("session_id") or payload.get("thread_id") or os.environ.get("CODEX_THREAD_ID") or "unknown"
    event_name = payload.get("hook_event_name") or "SessionStart"
    if not cwd:
        print("{}")
        return 0

    try:
        sender = {"agent": "codex", "session_id": session_id}
        snap = board.show_board(cwd, current_sender=sender, include_live_peers=False, recent_limit=5)
        notice = board.format_hook_notice(snap)
        repo_id = str(snap.get("repo_id") or "")
        state_path = _hook_state_path()
        now = time.time()

        if not notice:
            if session_id != "unknown":
                prev = _read_hook_state(state_path).get("sessions", {}).get(session_id)
                if prev is not None:
                    _record_hook_state(state_path, session_id, repo_id, None, now)
            print("{}")
            return 0

        digest = protocol.sha256_text(notice)
        if event_name == "UserPromptSubmit" and session_id != "unknown":
            prev = _read_hook_state(state_path).get("sessions", {}).get(session_id)
            if (
                isinstance(prev, dict)
                and prev.get("repo_id") == repo_id
                and prev.get("notice_sha256") == digest
            ):
                ttl = _resend_ttl()
                age = now - float(prev.get("emitted_ts", 0))
                if ttl <= 0 or age < ttl:
                    print("{}")
                    return 0

        if session_id != "unknown":
            _record_hook_state(state_path, session_id, repo_id, digest, now)

        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event_name,
                        "additionalContext": notice,
                    }
                },
                ensure_ascii=False,
            )
        )
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
