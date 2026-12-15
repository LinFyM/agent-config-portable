"""Unified CLI for local cross-agent messaging (Antigravity <-> Codex)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import uuid

from . import antigravity_adapter as agy
from . import board
from . import codex_adapter as codex
from . import opencode_adapter as opencode
from . import roster
from .protocol import PROTOCOL_VERSION, VALID_INTENTS, detect_sender, format_agent_message, parse_address, parse_reverse_range


def _read_message(args: argparse.Namespace) -> str:
    if args.message_file:
        return Path(args.message_file).read_text(encoding="utf-8")
    if args.message == "-":
        return sys.stdin.read()
    if args.message is not None:
        return args.message
    raise SystemExit("Provide either --message or --message-file")


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_health(args: argparse.Namespace) -> int:
    codex_status = codex.discover_codex_daemon(args.codex_socket)
    agy_status = agy.health(Path(args.antigravity_socket) if args.antigravity_socket else None)
    oc_status = opencode.health()
    sender = detect_sender()
    out = {
        "ok": bool(codex_status.get("ok") and agy_status.get("ok") and (not oc_status.get("available") or oc_status.get("ok"))),
        "protocol_version": PROTOCOL_VERSION,
        "caller": sender,
        "codex": {
            "ok": codex_status.get("ok", False),
            "status": codex_status.get("status"),
            "appServerVersion": codex_status.get("appServerVersion"),
            "socketPath": codex_status.get("socketPath"),
            "error": codex_status.get("error"),
        },
        "antigravity": agy_status,
        "opencode": oc_status,
    }
    _print_json(out)
    return 0 if out["ok"] else 1


def cmd_list(args: argparse.Namespace) -> int:
    results = {}
    if args.agent in ("codex", "all"):
        results["codex"] = codex.list_threads(
            limit=args.limit,
            search=args.search,
            cwd=args.cwd,
            archived=args.archived if args.archived else None,
            socket_path=args.codex_socket,
        )
    if args.agent in ("antigravity", "all"):
        results["antigravity"] = agy.list_conversations(
            page_size=args.limit,
            project_id=args.project_id,
            include_archived=bool(args.archived),
            socket_path=Path(args.antigravity_socket) if args.antigravity_socket else None,
        )
    if args.agent in ("opencode", "all"):
        if args.agent == "opencode" or opencode.default_db_path().is_file():
            results["opencode"] = opencode.list_sessions(
                limit=args.limit,
                search=args.search,
                cwd=args.cwd,
                archived=True if args.archived else False,
            )
        else:
            results["opencode"] = {"agent": "opencode", "available": False, "sessions": []}
    _print_json(results if args.agent == "all" else results[args.agent])
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    agent, session_id = parse_address(args.target, allow_readonly=True)
    if args.range is not None and args.turns is not None:
        raise ValueError("Use either --range X:Y or --turns N, not both")
    if args.range is not None:
        last_from, last_to = parse_reverse_range(args.range)
        turns_limit = last_to - last_from + 1
    else:
        turns_limit = 3 if args.turns is None else int(args.turns)
        last_from = 1
        last_to = turns_limit if turns_limit > 0 else None
    all_turns = bool(args.all or (args.range is None and turns_limit <= 0))

    if agent == "codex":
        res = codex.inspect_thread(
            session_id,
            turns_limit=turns_limit,
            full=args.full,
            socket_path=args.codex_socket,
            message_id=args.message_id,
            last_from=last_from,
            last_to=last_to,
            all_turns=all_turns,
            include_tools=args.include_tools,
        )
    elif agent == "antigravity":
        res = agy.inspect_conversation(
            session_id,
            turns_limit=turns_limit,
            full=args.full,
            message_id=args.message_id,
            socket_path=Path(args.antigravity_socket) if args.antigravity_socket else None,
            last_from=last_from,
            last_to=last_to,
            all_turns=all_turns,
            include_tools=args.include_tools,
        )
    else:
        res = opencode.inspect_session(
            session_id,
            turns_limit=turns_limit,
            full=args.full,
            last_from=last_from,
            last_to=last_to,
            all_turns=all_turns,
            include_tools=args.include_tools,
            message_id=args.message_id,
        )
    _print_json(res)
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    agent = args.agent.lower()
    if agent == "agy":
        agent = "antigravity"
    elif agent == "oc":
        agent = "opencode"

    if agent == "antigravity":
        if args.effort:
            raise ValueError("--effort is only supported for --agent codex")
        if args.wait_reply:
            raise ValueError("--wait-reply is only supported for --agent codex or opencode")
        if args.cwd:
            raise ValueError("--cwd is only supported for --agent codex or opencode; use --project-id for antigravity")
        if args.receipt:
            raise ValueError("--receipt is server-controlled for antigravity; pass --message-id for idempotent retries")
        if args.offload_threshold is not None:
            raise ValueError("--offload-threshold is only supported for --agent codex")
    elif agent == "opencode":
        if args.effort:
            raise ValueError("--effort is only supported for --agent codex; pass --model provider/model#variant for opencode")
        if args.project_id or args.tag:
            raise ValueError("--project-id and --tag are only supported for --agent antigravity")
        if args.receipt:
            raise ValueError("--receipt is server-controlled for opencode; pass --message-id for idempotent retries")
        if args.offload_threshold is not None:
            raise ValueError("--offload-threshold is only supported for --agent codex")
    else:
        if args.project_id or args.tag:
            raise ValueError("--project-id and --tag are only supported for --agent antigravity")

    sender = detect_sender(args.from_agent, args.from_session)
    raw_body = _read_message(args)
    msg_id = args.message_id or str(uuid.uuid4())
    formatted, msg_id = format_agent_message(
        raw_body,
        sender=sender,
        message_id=msg_id,
        in_reply_to=args.in_reply_to,
        include_reply_hint=bool(args.include_reply_hint),
        intent=args.intent,
    )
    receipt = Path(args.receipt) if args.receipt else None
    if agent == "codex":
        res = codex.start_thread(
            message=formatted,
            message_id=msg_id,
            sender=sender,
            cwd=args.cwd,
            title=args.title,
            model=args.model,
            effort=args.effort,
            verify_seconds=args.verify_seconds,
            wait_reply=args.wait_reply,
            reply_timeout=args.reply_timeout,
            receipt_path=receipt,
            socket_path=args.codex_socket,
            in_reply_to=args.in_reply_to,
            inline=bool(args.inline),
            offload_threshold=args.offload_threshold,
            summary=args.summary,
        )
    elif agent == "antigravity":
        res = agy.start_conversation(
            message=formatted,
            message_id=msg_id,
            sender=sender,
            title=args.title,
            project_id=args.project_id,
            model=args.model,
            tags=args.tag or None,
            in_reply_to=args.in_reply_to,
            socket_path=Path(args.antigravity_socket) if args.antigravity_socket else None,
        )
    else:
        res = opencode.start_session(
            message=formatted,
            message_id=msg_id,
            sender=sender,
            cwd=args.cwd,
            title=args.title,
            model=args.model,
            in_reply_to=args.in_reply_to,
            verify_seconds=min(args.verify_seconds, 60.0),
            wait_reply=args.wait_reply,
            reply_timeout=args.reply_timeout,
        )
    _print_json(res)
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    agent, session_id = parse_address(args.to)

    if agent == "antigravity":
        if args.mode is not None:
            raise ValueError("--mode is only supported for codex targets")
        if args.wait_reply:
            raise ValueError("--wait-reply is only supported for codex or opencode targets")
        if args.receipt:
            raise ValueError("--receipt is server-controlled for antigravity; pass --message-id for idempotent retries")
        if args.offload_threshold is not None:
            raise ValueError("--offload-threshold is only supported for codex targets")
    elif agent == "opencode":
        if args.mode is not None:
            raise ValueError("--mode is only supported for codex targets")
        if args.title:
            raise ValueError("--title on send is only supported for antigravity targets")
        if args.receipt:
            raise ValueError("--receipt is server-controlled for opencode; pass --message-id for idempotent retries")
        if args.offload_threshold is not None:
            raise ValueError("--offload-threshold is only supported for codex targets")
    else:
        if args.title:
            raise ValueError("--title on send is only supported for antigravity targets")

    sender = detect_sender(args.from_agent, args.from_session)
    raw_body = _read_message(args)
    msg_id = args.message_id or str(uuid.uuid4())
    formatted, msg_id = format_agent_message(
        raw_body,
        sender=sender,
        message_id=msg_id,
        in_reply_to=args.in_reply_to,
        include_reply_hint=bool(args.include_reply_hint),
        intent=args.intent,
    )
    receipt = Path(args.receipt) if args.receipt else None
    if agent == "codex":
        verify_sec = args.verify_seconds if args.verify_seconds is not None else 60.0
        res = codex.send_to_thread(
            thread_id=session_id,
            message=formatted,
            message_id=msg_id,
            sender=sender,
            mode=args.mode or "auto",
            verify_seconds=verify_sec,
            wait_reply=args.wait_reply,
            reply_timeout=args.reply_timeout,
            receipt_path=receipt,
            socket_path=args.codex_socket,
            in_reply_to=args.in_reply_to,
            inline=bool(args.inline),
            offload_threshold=args.offload_threshold,
            summary=args.summary,
        )
    elif agent == "antigravity":
        verify_sec = args.verify_seconds if args.verify_seconds is not None else 3.0
        res = agy.send_message(
            conversation_id=session_id,
            message=formatted,
            message_id=msg_id,
            sender=sender,
            title=args.title,
            in_reply_to=args.in_reply_to,
            verify_seconds=verify_sec,
            socket_path=Path(args.antigravity_socket) if args.antigravity_socket else None,
        )
    else:
        verify_sec = args.verify_seconds if args.verify_seconds is not None else 10.0
        res = opencode.send_message(
            session_id=session_id,
            message=formatted,
            message_id=msg_id,
            sender=sender,
            in_reply_to=args.in_reply_to,
            verify_seconds=verify_sec,
            wait_reply=args.wait_reply,
            reply_timeout=args.reply_timeout,
        )
    _print_json(res)
    return 0


def cmd_peers(args: argparse.Namespace) -> int:
    sender = detect_sender(args.from_agent, args.from_session)
    res = board.discover_live_peers(
        args.cwd,
        current_sender=sender,
        limit=args.limit,
        timeout=args.timeout,
        codex_socket=args.codex_socket,
        antigravity_socket=Path(args.antigravity_socket) if args.antigravity_socket else None,
    )
    _print_json(res)
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    sender = detect_sender(args.from_agent, args.from_session)
    files = list(args.file or []) + ([args.files] if getattr(args, "files", None) else [])
    if args.board_cmd == "claim":
        res = board.claim_workspace(
            args.cwd,
            sender,
            task=args.task,
            files=files or None,
            ttl_seconds=args.ttl,
            reconcile=not args.no_reconcile,
            codex_socket=args.codex_socket,
            antigravity_socket=Path(args.antigravity_socket) if args.antigravity_socket else None,
        )
        _print_json(res)
        return 0
    if args.board_cmd == "note":
        res = board.record_note(
            args.cwd,
            sender,
            summary=args.summary,
            files=files or None,
            evidence=args.evidence,
            ttl_seconds=args.ttl,
        )
        _print_json(res)
        return 0
    if args.board_cmd == "release":
        res = board.release_workspace(
            args.cwd,
            sender,
            summary=args.summary,
            files=files or None,
            evidence=args.evidence,
        )
        _print_json(res)
        return 0
    if args.board_cmd == "show":
        snap = board.show_board(
            args.cwd,
            current_sender=sender,
            include_live_peers=not args.snapshot_only,
            recent_limit=args.limit,
            peer_timeout=args.timeout,
            codex_socket=args.codex_socket,
            antigravity_socket=Path(args.antigravity_socket) if args.antigravity_socket else None,
        )
        if args.brief:
            notice = board.format_hook_notice(snap)
            if notice:
                print(notice)
        else:
            _print_json(snap)
        return 0
    raise ValueError(f"Unknown board subcommand: {args.board_cmd!r}")


def cmd_roster(args: argparse.Namespace) -> int:
    sender = detect_sender(args.from_agent, args.from_session)
    agy_sock = Path(args.antigravity_socket) if args.antigravity_socket else None
    if args.roster_cmd == "register":
        res = roster.register_roster(
            args.cwd,
            sender,
            role=args.role,
            purpose=args.purpose,
            aliases=args.alias,
            scope=args.scope,
            replaces=args.replaces,
            address_override=args.address,
            reconcile=not args.no_reconcile,
            codex_socket=args.codex_socket,
            antigravity_socket=agy_sock,
        )
        _print_json(res)
        return 0
    if args.roster_cmd == "unregister":
        res = roster.unregister_roster(
            args.cwd,
            sender,
            address_override=args.address,
            reason=args.reason,
        )
        _print_json(res)
        return 0
    if args.roster_cmd == "prune":
        res = roster.prune_roster(
            args.cwd,
            codex_socket=args.codex_socket,
            antigravity_socket=agy_sock,
        )
        _print_json(res)
        return 0
    if args.roster_cmd == "show":
        res = roster.show_roster(
            args.cwd,
            current_sender=sender,
            include_live=not args.snapshot_only,
            limit=args.limit,
            timeout=args.timeout,
            codex_socket=args.codex_socket,
            antigravity_socket=agy_sock,
        )
        _print_json(res)
        return 0
    if args.roster_cmd == "find":
        res = roster.find_roster(
            args.cwd,
            args.query,
            current_sender=sender,
            include_live=not args.snapshot_only,
            limit=args.limit,
            timeout=args.timeout,
            codex_socket=args.codex_socket,
            antigravity_socket=agy_sock,
        )
        _print_json(res)
        return 0
    raise ValueError(f"Unknown roster subcommand: {args.roster_cmd!r}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent-bridge",
        description="Local bidirectional messaging bridge between Antigravity and Codex sessions.",
    )
    p.add_argument("--codex-socket", help="Override Codex app-server Unix control socket path")
    p.add_argument("--antigravity-socket", help="Override Antigravity sidecar bridge Unix socket path")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("health", help="Check reachability of Codex daemon and Antigravity bridge")
    sp.set_defaults(func=cmd_health)

    sp = sub.add_parser("list", help="List sessions on codex, antigravity, opencode, or all")
    sp.add_argument("--agent", choices=("codex", "antigravity", "opencode", "all"), default="all")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--search", help="Search term (codex/opencode)")
    sp.add_argument("--cwd", help="Filter by cwd (codex/opencode)")
    sp.add_argument("--project-id", help="Filter by projectId (antigravity)")
    sp.add_argument("--archived", action="store_true")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("inspect", help="Inspect a target session's status and clean conversation history")
    sp.add_argument("--target", required=True, help="Target address: codex:<id>, antigravity:<id>, or opencode:<id>")
    sp.add_argument("--range", help="1-based reverse turn range X:Y (1=latest, e.g. 1:3, 4:10, or 10:4; single X reads turn X)")
    sp.add_argument("--turns", type=int, default=None, help="Shorthand for --range 1:N (default: 1:3; 0 = all)")
    sp.add_argument("--all", action="store_true", help="Return all conversational turns from start to latest")
    sp.add_argument("--full", action="store_true", help="Include complete untruncated user/assistant message text")
    sp.add_argument("--include-tools", action="store_true", help="Also include tool call names/outputs (default: clean conversation only)")
    sp.add_argument("--message-id", help="Check observed/processed evidence for a specific message ID")
    sp.set_defaults(func=cmd_inspect)

    sp = sub.add_parser("start", help="Start a new session on codex, antigravity, or opencode with an initial message")
    sp.add_argument("--agent", choices=("codex", "antigravity", "agy", "opencode", "oc"), required=True)
    sp.add_argument("--cwd", help="Working directory (codex/opencode)")
    sp.add_argument("--title", help="Session title")
    sp.add_argument("--project-id", help="Antigravity projectId (antigravity only)")
    sp.add_argument("--model", help="Explicit model ID (for opencode: provider/model#variant)")
    sp.add_argument("--effort", help="Reasoning effort override (codex only: low|medium|high|xhigh|max|ultra)")
    sp.add_argument("--tag", action="append", help="Tag (antigravity only, repeatable)")
    sp.add_argument("--message", help="Inline message text (or '-' for stdin)")
    sp.add_argument("--message-file", help="UTF-8 file containing the message")
    sp.add_argument("--message-id", help="Explicit idempotency UUID/ID")
    sp.add_argument("--in-reply-to", help="Message ID being replied to")
    sp.add_argument("--intent", choices=VALID_INTENTS, default="decision", help="Message intent: decision (default, requires judgment/action) or fyi (non-blocking notice, no reply needed)")
    sp.add_argument("--from-agent", help="Override detected sender agent (metadata/diagnostics)")
    sp.add_argument("--from-session", help="Override detected sender session ID (metadata/diagnostics)")
    sp.add_argument("--include-reply-hint", action="store_true", help="Opt-in: append [reply-via] command hint")
    sp.add_argument("--summary", help="Optional concise summary for Codex offloaded payload stub")
    sp.add_argument("--inline", action="store_true", help="Force inline Codex delivery without payload offloading")
    sp.add_argument("--offload-threshold", type=int, default=None, help="Override Codex payload offload char threshold (default: 600; 0 disables)")
    sp.add_argument("--receipt", help="Explicit receipt JSON path (codex only)")
    sp.add_argument("--verify-seconds", type=float, default=60.0)
    sp.add_argument("--wait-reply", action="store_true", help="Wait for turn completion (codex/opencode)")
    sp.add_argument("--reply-timeout", type=float, default=300.0)
    sp.set_defaults(func=cmd_start)

    sp = sub.add_parser("send", help="Send an agent-bridge message to an existing codex, antigravity, or opencode session")
    sp.add_argument("--to", required=True, help="Target address: codex:<id>, antigravity:<id>, or opencode:<id>")
    sp.add_argument("--message", help="Inline message text (or '-' for stdin)")
    sp.add_argument("--message-file", help="UTF-8 file containing the message")
    sp.add_argument("--title", help="Notification title (antigravity only)")
    sp.add_argument("--message-id", help="Explicit idempotency UUID/ID")
    sp.add_argument("--in-reply-to", help="Message ID being replied to")
    sp.add_argument("--intent", choices=VALID_INTENTS, default="decision", help="Message intent: decision (default, requires judgment/action) or fyi (non-blocking notice, no reply needed)")
    sp.add_argument("--from-agent", help="Override detected sender agent (metadata/diagnostics)")
    sp.add_argument("--from-session", help="Override detected sender session ID (metadata/diagnostics)")
    sp.add_argument("--include-reply-hint", action="store_true", help="Opt-in: append [reply-via] command hint")
    sp.add_argument("--summary", help="Optional concise summary for Codex offloaded payload stub")
    sp.add_argument("--inline", action="store_true", help="Force inline Codex delivery without payload offloading")
    sp.add_argument("--offload-threshold", type=int, default=None, help="Override Codex payload offload char threshold (default: 600; 0 disables)")
    sp.add_argument("--mode", choices=("auto", "steer", "start"), help="Codex delivery mode (default: auto)")
    sp.add_argument("--receipt", help="Explicit receipt JSON path (codex only)")
    sp.add_argument("--verify-seconds", type=float, default=None, help="Verify wait seconds (default: 60 codex, 3 antigravity, 10 opencode)")
    sp.add_argument("--wait-reply", action="store_true", help="Wait for turn completion (codex/opencode)")
    sp.add_argument("--reply-timeout", type=float, default=300.0)
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("peers", help="Discover concurrent Codex, Antigravity, and OpenCode sessions in the same repository")
    sp.add_argument("--cwd", default=".", help="Workspace directory (resolved to git common-dir / checkout root)")
    sp.add_argument("--limit", type=int, default=8)
    sp.add_argument("--timeout", type=float, default=1.0, help="Concurrent peer discovery deadline in seconds")
    sp.add_argument("--from-agent", help="Override caller agent identity")
    sp.add_argument("--from-session", help="Override caller session ID")
    sp.set_defaults(func=cmd_peers)

    sp = sub.add_parser("board", help="Shared workspace activity board (advisory file claims and recent notes)")
    sp.add_argument("--from-agent", help="Override caller agent identity")
    sp.add_argument("--from-session", help="Override caller session ID")
    bsub = sp.add_subparsers(dest="board_cmd", required=True)

    bp = bsub.add_parser("claim", help="Register or renew an advisory claim for files/tasks in a workspace")
    bp.add_argument("--cwd", default=".")
    bp.add_argument("--task", required=True, help="Short description of current task")
    bp.add_argument("--file", action="append", help="Relative path or glob inside workspace (repeatable)")
    bp.add_argument("--files", help="Comma-separated paths/globs inside workspace")
    bp.add_argument("--ttl", type=int, default=board.DEFAULT_CLAIM_TTL, help="Claim lease TTL in seconds")
    bp.add_argument("--no-reconcile", action="store_true", help="Skip live archival sweep of existing claims")
    bp.set_defaults(func=cmd_board)

    bp = bsub.add_parser("note", help="Record a recent workspace change note for peer agents")
    bp.add_argument("--cwd", default=".")
    bp.add_argument("--summary", required=True, help="Short summary of what changed and why")
    bp.add_argument("--file", action="append", help="Relative path inside workspace (repeatable)")
    bp.add_argument("--files", help="Comma-separated paths inside workspace")
    bp.add_argument("--evidence", help="Optional commit SHA or verification summary")
    bp.add_argument("--ttl", type=int, default=board.DEFAULT_NOTE_TTL, help="Note retention TTL in seconds")
    bp.set_defaults(func=cmd_board)

    bp = bsub.add_parser("release", help="Release current session's claim and optionally post completion summary")
    bp.add_argument("--cwd", default=".")
    bp.add_argument("--summary", help="Optional completion summary to record in recent notes")
    bp.add_argument("--file", action="append", help="Changed file path inside workspace (repeatable)")
    bp.add_argument("--files", help="Comma-separated changed file paths")
    bp.add_argument("--evidence", help="Optional commit SHA or verification summary")
    bp.set_defaults(func=cmd_board)

    bp = bsub.add_parser("show", help="Show workspace roster, claims, sibling worktrees, recent notes, and peer sessions")
    bp.add_argument("--cwd", default=".")
    bp.add_argument("--limit", type=int, default=8)
    bp.add_argument("--timeout", type=float, default=1.0, help="Live peer lookup deadline in seconds")
    bp.add_argument("--snapshot-only", action="store_true", help="Read local board + fresh cache only (no RPC)")
    bp.add_argument("--brief", action="store_true", help="Print metadata-only hook notice text")
    bp.set_defaults(func=cmd_board)

    sp = sub.add_parser("roster", help="Self-maintaining per-repository active session roster (roles & purposes)")
    sp.add_argument("--from-agent", help="Override caller agent identity")
    sp.add_argument("--from-session", help="Override caller session ID")
    rsub = sp.add_subparsers(dest="roster_cmd", required=True)

    rp = rsub.add_parser("register", help="Register or update a session's project role and purpose")
    rp.add_argument("--cwd", default=".")
    rp.add_argument("--role", required=True, help="Concise project role (e.g. 总负责人, 固定执行, 方案头脑风暴)")
    rp.add_argument("--purpose", required=True, help="Concise description of what this session owns or does")
    rp.add_argument("--alias", action="append", help="Alternative name/nickname for lookup (repeatable or comma-separated)")
    rp.add_argument("--scope", help="Optional files, modules, or domain owned by this session")
    rp.add_argument("--replaces", action="append", help="Predecessor address replaced by this session (repeatable)")
    rp.add_argument("--address", help="Explicit target address <agent>:<id> (defaults to current session)")
    rp.add_argument("--no-reconcile", action="store_true", help="Skip live archival sweep before registering")
    rp.set_defaults(func=cmd_roster)

    rp = rsub.add_parser("show", help="Show active project roster, unregistered live peers, and recently retired sessions")
    rp.add_argument("--cwd", default=".")
    rp.add_argument("--limit", type=int, default=12)
    rp.add_argument("--timeout", type=float, default=1.0)
    rp.add_argument("--snapshot-only", action="store_true", help="Read local board only without live reconciliation")
    rp.set_defaults(func=cmd_roster)

    rp = rsub.add_parser("find", help="Find project sessions matching a role, alias, purpose, title, or address")
    rp.add_argument("--cwd", default=".")
    rp.add_argument("--query", required=True, help="Case-insensitive keyword to match against role/aliases/purpose/title")
    rp.add_argument("--limit", type=int, default=12)
    rp.add_argument("--timeout", type=float, default=1.0)
    rp.add_argument("--snapshot-only", action="store_true")
    rp.set_defaults(func=cmd_roster)

    rp = rsub.add_parser("unregister", help="Explicitly retire a session from the project roster")
    rp.add_argument("--cwd", default=".")
    rp.add_argument("--address", help="Explicit target address <agent>:<id> (defaults to current session)")
    rp.add_argument("--reason", default="ended", help="Short retirement reason")
    rp.set_defaults(func=cmd_roster)

    rp = rsub.add_parser("prune", help="Reconcile roster and claims against live runtimes, removing archived/deleted sessions")
    rp.add_argument("--cwd", default=".")
    rp.set_defaults(func=cmd_roster)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as err:
        print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
