#!/usr/bin/env python3
"""Antigravity SessionStart hook: fast snapshot-only, metadata-only peer awareness notice."""
from __future__ import annotations

import json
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

    cwd = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
    conv_id = payload.get("conversationId") or ""
    if not cwd:
        print("{}")
        return 0

    try:
        sender = {"agent": "antigravity", "session_id": conv_id or "unknown"}
        # Snapshot-only (board.json + short freshness peer_cache.json): guarantees <0.1s latency.
        snap = board.show_board(cwd, current_sender=sender, include_live_peers=False, recent_limit=5)
        notice = board.format_hook_notice(snap)
        if notice:
            print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}, ensure_ascii=False))
        else:
            print("{}")
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
