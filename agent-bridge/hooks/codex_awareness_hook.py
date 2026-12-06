#!/usr/bin/env python3
"""Codex SessionStart / UserPromptSubmit hook: fast snapshot-only, metadata-only peer awareness notice."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge import board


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
        if notice:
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
        else:
            print("{}")
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
