"""Protocol v1: addressing, canonical framing, idempotent receipts, anti-loop guard, and metadata-only audit."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import time
import uuid


PROTOCOL_VERSION = "agent_bridge_v1"
SUPPORTED_AGENTS = ("codex", "antigravity", "opencode")
READABLE_AGENTS = ("codex", "antigravity", "opencode")
AGENT_PREFIX = "由 Agent 发送："
LEGACY_AGENT_PREFIXES = ("由 Agent 发送：", "由agent发送：")
AGENT_DISPLAY_NAMES = {
    "codex": "Codex",
    "antigravity": "Antigravity",
    "opencode": "OpenCode",
    "cli": "CLI",
}
_HEADER_MSG_ID_RE = re.compile(r"\[msg:\s*([A-Za-z0-9][A-Za-z0-9_-]{7,95})\]")

DELIVERY_DONE_STATUSES = frozenset({"accepted", "observed", "processed", "steered", "processing_verified"})
DELIVERY_AMBIGUOUS_STATUSES = frozenset({"creating", "sending", "delivery_unknown"})

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,127}$")
_SAFE_MSG_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def state_dir() -> Path:
    base = Path(os.environ.get("AGENT_BRIDGE_STATE_DIR", Path.home() / ".local" / "state" / "agent-bridge"))
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def default_sidecar_socket() -> Path:
    override = os.environ.get("AGENT_BRIDGE_ANTIGRAVITY_SOCK")
    if override:
        return Path(override)
    return state_dir() / "antigravity.sock"


def receipts_dir() -> Path:
    path = state_dir() / "receipts"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def audit_log_path() -> Path:
    return state_dir() / "audit.jsonl"


def chain_state_path() -> Path:
    return state_dir() / "chain_state.json"


def validate_session_id(session_id: str) -> str:
    sid = session_id.strip()
    if not _SAFE_ID_RE.match(sid) or ".." in sid:
        raise ValueError(f"Invalid session ID {session_id!r}")
    return sid


def validate_message_id(message_id: str) -> str:
    mid = message_id.strip()
    if not _SAFE_MSG_ID_RE.match(mid) or ".." in mid:
        raise ValueError(f"Invalid message ID {message_id!r}")
    return mid


def server_receipt_path(target_agent: str, message_id: str) -> Path:
    agent = target_agent.strip().lower()
    if agent not in SUPPORTED_AGENTS:
        raise ValueError(f"Unsupported target agent {target_agent!r}")
    mid = validate_message_id(message_id)
    path = (receipts_dir() / f"{agent}-{mid}.json").resolve()
    root = receipts_dir().resolve()
    if path.parent != root:
        raise ValueError("Resolved receipt path escaped receipts directory")
    return path


def parse_address(address: str, *, allow_readonly: bool = False) -> tuple[str, str]:
    """Parse '<agent>:<session_id>', 'codex://threads/<id>', or 'conversation://<id>'."""
    raw = address.strip()
    m = re.match(r"^codex://threads/([A-Za-z0-9._-]+)$", raw)
    if m:
        return "codex", validate_session_id(m.group(1))
    m = re.match(r"^conversation://([A-Za-z0-9._-]+)$", raw)
    if m:
        return "antigravity", validate_session_id(m.group(1))
    if ":" not in raw:
        raise ValueError(f"Invalid target address {address!r}; expected '<agent>:<session_id>'")
    agent, session_id = raw.split(":", 1)
    agent = agent.strip().lower()
    if agent == "agy":
        agent = "antigravity"
    elif agent == "oc":
        agent = "opencode"
    allowed = READABLE_AGENTS if allow_readonly else SUPPORTED_AGENTS
    if agent not in allowed:
        raise ValueError(f"Unsupported agent {agent!r}; expected one of {', '.join(allowed)}")
    return agent, validate_session_id(session_id)


def parse_reverse_range(spec: str) -> tuple[int, int]:
    """Parse 1-based reverse turn range 'X:Y' (or 'X-Y' or single 'X'), normalizing to (lo, hi) with 1 <= lo <= hi."""
    raw = (spec or "").strip()
    m = re.match(r"^(\d+)\s*[:\-]\s*(\d+)$", raw)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
    elif re.match(r"^\d+$", raw):
        a = b = int(raw)
    else:
        raise ValueError(f"Invalid --range {spec!r}; expected 1-based reverse turn range X:Y (e.g. 1:4 or 5:12)")
    if a < 1 or b < 1:
        raise ValueError(f"Invalid --range {spec!r}; reverse turn indices must be >= 1 (1 = latest turn)")
    return (a, b) if a <= b else (b, a)


def build_history_pagination(
    address: str,
    *,
    returned_turns: int,
    last_from: int,
    last_to: int | None,
    all_turns: bool,
    has_older: bool,
    total_turns: int | None = None,
    from_latest_range: list[int] | None = None,
    turn_index_range: list[int] | None = None,
    source_path: str | None = None,
) -> dict:
    """Build uniform reverse-range history metadata and exact follow-up commands for models."""
    eff_from = max(1, int(last_from))
    eff_to = int(last_to) if (last_to is not None and int(last_to) >= eff_from) else None
    window = (eff_to - eff_from + 1) if eff_to is not None else max(returned_turns, 4)
    next_from = (from_latest_range[1] + 1) if from_latest_range else (eff_from + returned_turns)
    next_batch = max(window, 8)
    next_to = next_from + next_batch - 1
    if total_turns is not None and total_turns >= next_from:
        next_to = min(next_to, total_turns)
    info: dict = {
        "returned_turns": returned_turns,
        "requested_from_latest": None if all_turns else [eff_from, eff_to],
        "from_latest_range": from_latest_range,
        "has_older": bool(has_older),
        "all_returned": bool(all_turns or not has_older),
        "read_older_command": (
            f"agent-bridge inspect --target {address} --full --range {next_from}:{next_to}"
            if has_older
            else None
        ),
        "read_all_command": (
            f"agent-bridge inspect --target {address} --full --all"
            if has_older
            else None
        ),
    }
    if total_turns is not None:
        info["total_turns"] = total_turns
        max_seen = from_latest_range[1] if from_latest_range else (eff_from - 1 + returned_turns)
        info["older_turns_count"] = max(0, total_turns - max_seen) if has_older else 0
    if turn_index_range is not None:
        info["turn_index_range"] = turn_index_range
    if source_path:
        info["source_path"] = source_path
    return info


def detect_sender(
    from_agent: str | None = None,
    from_session: str | None = None,
    host: str | None = None,
) -> dict[str, str]:
    agent = (from_agent or "").strip().lower()
    session = (from_session or "").strip()
    if agent == "agy":
        agent = "antigravity"

    if not agent:
        if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
            agent = "antigravity"
        elif os.environ.get("CODEX_THREAD_ID"):
            agent = "codex"
        elif os.environ.get("OPENCODE_SESSION_ID"):
            agent = "opencode"
        else:
            agent = "cli"

    if not session:
        if agent == "antigravity":
            session = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        elif agent == "codex":
            session = os.environ.get("CODEX_THREAD_ID", "").strip()
        elif agent == "opencode":
            session = os.environ.get("OPENCODE_SESSION_ID", "").strip()

    if session and session != "unknown":
        session = validate_session_id(session)
    resolved_host = (host or socket.gethostname() or "localhost").strip()
    return {
        "agent": agent,
        "session_id": session or "unknown",
        "host": resolved_host,
    }


def has_agent_prefix(text: str) -> bool:
    return any(text.startswith(prefix) for prefix in LEGACY_AGENT_PREFIXES)


def extract_header_message_id(text: str) -> str | None:
    first_line = text.partition("\n")[0]
    if not has_agent_prefix(first_line):
        return None
    m = _HEADER_MSG_ID_RE.search(first_line)
    return m.group(1) if m else None


def contains_message_id_marker(text: str, message_id: str) -> bool:
    return f"[msg: {message_id}]" in text or f"[msg:{message_id}]" in text


def format_agent_message(
    body: str,
    sender: dict[str, str],
    message_id: str | None = None,
    in_reply_to: str | None = None,
    include_reply_hint: bool = False,
) -> tuple[str, str]:
    """Always generate canonical written-standard header; treat body strictly as payload text."""
    text = body.strip()
    if not text:
        raise ValueError("Message body is empty")
    msg_id = validate_message_id(message_id) if message_id else str(uuid.uuid4())
    reply_id = validate_message_id(in_reply_to) if in_reply_to else None

    from_agent = (sender.get("agent") or "unknown").strip().lower()
    from_display = AGENT_DISPLAY_NAMES.get(from_agent, from_agent.capitalize())
    from_session = sender.get("session_id", "unknown")
    host = sender.get("host", "localhost")
    header = f"{AGENT_PREFIX}{from_display} (id: {from_session}, host: {host}) [msg: {msg_id}]"
    if reply_id:
        header += f" [reply_to: {reply_id}]"

    lines = [header]
    if include_reply_hint and from_agent in SUPPORTED_AGENTS and from_session != "unknown":
        lines.append(
            f"[reply-via] agent-bridge send --to {from_agent}:{from_session} "
            f"--in-reply-to {msg_id} --message-file <utf8-file>"
        )
    lines.append("")
    lines.append(text)
    return "\n".join(lines), msg_id


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def append_audit(event: dict) -> None:
    """Append metadata-only audit entry (never store message body or secrets)."""
    path = audit_log_path()
    sanitized = {k: v for k, v in event.items() if k not in {"message", "body", "token", "csrf"}}
    record = {"ts_utc": utc_now(), "protocol_version": PROTOCOL_VERSION, **sanitized}
    line = json.dumps(record, ensure_ascii=False) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


@contextmanager
def receipt_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("w", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def compute_request_binding(
    operation: str,
    target_agent: str,
    target_session: str | None,
    sender: dict[str, str],
    body_sha256: str,
    in_reply_to: str | None = None,
    create_params: dict | None = None,
) -> dict:
    return {
        "operation": operation,
        "target_agent": target_agent,
        "target_session": target_session or "",
        "sender_agent": sender.get("agent", ""),
        "sender_session": sender.get("session_id", ""),
        "body_sha256": body_sha256,
        "in_reply_to": in_reply_to or "",
        "create_params": create_params or {},
    }


def load_or_init_receipt(
    path: Path,
    target_agent: str,
    target_session: str | None,
    message: str,
    message_id: str,
    sender: dict[str, str],
    *,
    operation: str = "send",
    in_reply_to: str | None = None,
    create_params: dict | None = None,
    body_sha256: str | None = None,
) -> dict:
    digest = body_sha256 or sha256_text(message)
    binding = compute_request_binding(
        operation=operation,
        target_agent=target_agent,
        target_session=target_session,
        sender=sender,
        body_sha256=digest,
        in_reply_to=in_reply_to,
        create_params=create_params,
    )
    if path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
        existing_binding = record.get("binding")
        if existing_binding is not None:
            if existing_binding != binding:
                raise RuntimeError(
                    f"Receipt {path} conflict: message_id {message_id} is bound to different "
                    "operation, target, sender, or body; nothing sent"
                )
        else:
            # Backward compatibility with pre-v1 receipts
            if (
                record.get("target_agent") != target_agent
                or record.get("target_session") != target_session
                or record.get("message") != message
            ):
                raise RuntimeError(f"Receipt {path} belongs to a different target or message; nothing sent")
        return record

    record = {
        "schema_version": "agent_bridge_delivery_v1",
        "protocol_version": PROTOCOL_VERSION,
        "created_utc": utc_now(),
        "operation": operation,
        "message_id": validate_message_id(message_id),
        "in_reply_to": in_reply_to,
        "sender": sender,
        "target_agent": target_agent,
        "target_session": target_session or "",
        "body_sha256": digest,
        "binding": binding,
        "status": "new",
    }
    atomic_write_json(path, record)
    return record


def check_and_record_chain_guard(
    sender: dict[str, str],
    target_agent: str,
    target_session: str | None,
    message_id: str,
    in_reply_to: str | None = None,
    *,
    max_depth: int | None = None,
    window_seconds: int | None = None,
    max_per_window: int | None = None,
    ttl_seconds: int | None = None,
) -> dict:
    """Track reply-chain pairing/depth; optional depth, TTL, and pair rate limits are disabled (0) by default."""
    depth_limit = max_depth if max_depth is not None else int(os.environ.get("AGENT_BRIDGE_MAX_DEPTH", "0"))
    win_sec = window_seconds if window_seconds is not None else int(os.environ.get("AGENT_BRIDGE_WINDOW_SECONDS", "600"))
    rate_limit = max_per_window if max_per_window is not None else int(os.environ.get("AGENT_BRIDGE_RATE_LIMIT", "0"))
    chain_ttl = ttl_seconds if ttl_seconds is not None else int(os.environ.get("AGENT_BRIDGE_CHAIN_TTL", "0"))

    cpath = chain_state_path()
    now = time.time()
    sender_addr = f"{sender.get('agent', 'unknown')}:{sender.get('session_id', 'unknown')}"
    target_addr = f"{target_agent}:{target_session or 'new'}"
    pair_key = f"{sender_addr}->{target_addr}"

    with receipt_lock(cpath):
        data = (
            json.loads(cpath.read_text(encoding="utf-8"))
            if cpath.exists()
            else {"messages": {}, "expired": {}, "pairs": {}}
        )
        messages: dict = data.setdefault("messages", {})
        expired: dict = data.setdefault("expired", {})
        pairs: dict = data.setdefault("pairs", {})

        # Only expire messages when an explicit positive TTL is configured
        if chain_ttl > 0:
            expired_retention = max(chain_ttl * 2, 7 * 86400)
            for mid in [k for k, v in messages.items() if now - float(v.get("ts", 0)) > chain_ttl]:
                expired[mid] = now
                del messages[mid]
            for mid in [k for k, ts in expired.items() if now - float(ts) > expired_retention]:
                del expired[mid]
        for pk in list(pairs.keys()):
            recent = [t for t in pairs[pk] if now - float(t) <= win_sec]
            if recent:
                pairs[pk] = recent
            else:
                del pairs[pk]

        # Idempotent replay for already-recorded message_id
        if message_id in messages:
            existing = messages[message_id]
            return {
                "depth": existing["depth"],
                "chain_root": existing["chain_root"],
                "known_parent": existing.get("known_parent", True),
                "replayed": True,
            }

        depth = 0
        chain_root = message_id
        known_parent = True
        if in_reply_to:
            if chain_ttl > 0 and in_reply_to in expired:
                raise RuntimeError(f"reply_to {in_reply_to} is a known expired message (TTL={chain_ttl}s)")
            parent = messages.get(in_reply_to)
            if parent:
                parent_sender = parent.get("sender_addr")
                parent_target = parent.get("target_addr")
                if (
                    target_session
                    and parent_sender
                    and parent_target
                    and not parent_target.endswith(":new")
                    and {sender_addr, target_addr} != {parent_sender, parent_target}
                ):
                    raise RuntimeError(
                        f"reply_to {in_reply_to} pairing mismatch: expected pair "
                        f"{parent_sender} <-> {parent_target}, got {sender_addr} -> {target_addr}"
                    )
                depth = int(parent.get("depth", 0)) + 1
                chain_root = parent.get("chain_root", in_reply_to)
            else:
                # Untracked historical message ID (e.g. sent before chain_state existed)
                known_parent = False
                depth = 1
                chain_root = in_reply_to

        if depth_limit > 0 and depth > depth_limit:
            raise RuntimeError(
                f"Cross-agent reply chain depth {depth} exceeds limit {depth_limit}; stopping to prevent loop"
            )

        if rate_limit > 0:
            recent_pair = pairs.get(pair_key, [])
            if len(recent_pair) >= rate_limit:
                raise RuntimeError(
                    f"Cross-agent rate limit exceeded for {pair_key} ({len(recent_pair)}/{rate_limit} in {win_sec}s)"
                )
            recent_pair.append(now)
            pairs[pair_key] = recent_pair
        messages[message_id] = {
            "ts": now,
            "depth": depth,
            "chain_root": chain_root,
            "in_reply_to": in_reply_to,
            "known_parent": known_parent,
            "sender_addr": sender_addr,
            "target_addr": target_addr,
        }
        atomic_write_json(cpath, data)
        return {
            "depth": depth,
            "chain_root": chain_root,
            "known_parent": known_parent,
            "replayed": False,
        }


def rebind_chain_target(message_id: str, target_agent: str, target_session: str) -> bool:
    """Bind a 'start' message's temporary ':new' target to its concrete created session ID."""
    mid = validate_message_id(message_id)
    sid = validate_session_id(target_session)
    agent = target_agent.strip().lower()
    if agent not in SUPPORTED_AGENTS:
        raise ValueError(f"Unsupported agent {target_agent!r}")
    cpath = chain_state_path()
    if not cpath.exists():
        return False
    with receipt_lock(cpath):
        data = json.loads(cpath.read_text(encoding="utf-8"))
        entry = data.get("messages", {}).get(mid)
        if not entry:
            return False
        new_addr = f"{agent}:{sid}"
        if entry.get("target_addr") == new_addr:
            return True
        if not str(entry.get("target_addr", "")).endswith(":new"):
            raise RuntimeError(
                f"Cannot rebind message {mid}: already bound to {entry.get('target_addr')}, not :new"
            )
        entry["target_addr"] = new_addr
        entry["rebound_utc"] = utc_now()
        atomic_write_json(cpath, data)
        return True
