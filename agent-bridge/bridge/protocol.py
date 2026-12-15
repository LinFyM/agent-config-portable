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
_OFFLOAD_PATH_RE = re.compile(r"完整正文见\s*`([^`\n]+?\.md)`")

DEFAULT_CODEX_OFFLOAD_CHARS = 600
DEFAULT_OFFLOAD_PREVIEW_CHARS = 180
DEFAULT_OFFLOAD_SUMMARY_CHARS = 240
DEFAULT_MESSAGE_RETENTION_DAYS = 30
DEFAULT_CHAIN_MAX_ENTRIES = 2000
DEFAULT_AUDIT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_LOCK_PRUNE_INTERVAL = 3600
DEFAULT_STALE_LOCK_AGE = 86400
VALID_INTENTS = ("decision", "fyi")
DEFAULT_FREQ_WARN_WINDOW = 3600
DEFAULT_FREQ_WARN_THRESHOLD = 6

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


def messages_dir() -> Path:
    path = state_dir() / "messages"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def message_payload_path(message_id: str) -> Path:
    mid = validate_message_id(message_id)
    root = messages_dir().resolve()
    path = (root / f"{mid}.md").resolve()
    if path.parent != root:
        raise ValueError("Resolved message payload path escaped messages directory")
    return path


def codex_offload_threshold(override: int | None = None, *, inline: bool = False) -> int:
    """Character threshold above which Codex payloads offload to local message files (0 disables)."""
    if inline:
        return 0
    if override is not None:
        return max(0, int(override))
    raw = os.environ.get("AGENT_BRIDGE_CODEX_OFFLOAD_CHARS", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_CODEX_OFFLOAD_CHARS


def split_framed_message(formatted: str) -> tuple[str, str]:
    """Split canonical agent-bridge header preamble and payload body."""
    if has_agent_prefix(formatted) and "\n\n" in formatted:
        preamble, body = formatted.split("\n\n", 1)
        return preamble, body
    return "", formatted


def _compact_preview(text: str, max_chars: int) -> str:
    lines = [" ".join(line.strip().split()) for line in text.splitlines() if line.strip()]
    joined = " / ".join(lines)
    if len(joined) <= max_chars:
        return joined
    return joined[: max(1, max_chars - 1)].rstrip() + "…"


def write_offloaded_message(message_id: str, full_formatted: str) -> Path:
    """Atomically persist full framed message (0600) and opportunistically prune old files."""
    path = message_payload_path(message_id)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.partial")
    tmp.write_text(full_formatted.rstrip("\n") + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)

    # Best-effort TTL pruning for old offloaded messages
    try:
        raw_days = os.environ.get("AGENT_BRIDGE_MESSAGE_RETENTION_DAYS", "").strip()
        days = int(raw_days) if raw_days else DEFAULT_MESSAGE_RETENTION_DAYS
        if days > 0:
            cutoff = time.time() - days * 86400
            for item in messages_dir().glob("*.md"):
                if item.name == path.name:
                    continue
                try:
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                except OSError:
                    pass
    except Exception:
        pass
    return path


def build_offloaded_stub(
    full_formatted: str,
    payload_path: Path,
    *,
    summary: str | None = None,
    preview_chars: int = DEFAULT_OFFLOAD_PREVIEW_CHARS,
) -> tuple[str, int]:
    """Build compact Codex user-turn stub pointing to the offloaded message file."""
    preamble, body = split_framed_message(full_formatted)
    body_chars = len(body)
    if summary and summary.strip():
        snippet = _compact_preview(summary.strip(), DEFAULT_OFFLOAD_SUMMARY_CHARS)
    else:
        snippet = _compact_preview(body, preview_chars)
    stub_body = (
        f"[长消息已落盘] 共 {body_chars} 字符，完整正文见 `{payload_path}`（请先读取该文件再处理）。\n"
        f"摘要：{snippet}"
    )
    if preamble:
        return f"{preamble}\n\n{stub_body}", body_chars
    return stub_body, body_chars


def extract_offloaded_message_path(text: str) -> Path | None:
    """Extract and strictly validate an offloaded payload path inside messages_dir()."""
    if not text or not has_agent_prefix(text):
        return None
    m = _OFFLOAD_PATH_RE.search(text)
    if not m:
        return None
    raw_path = m.group(1).strip()
    try:
        resolved = Path(raw_path).expanduser().resolve()
        root = messages_dir().resolve()
        if resolved.parent != root:
            return None
        stem = validate_message_id(resolved.stem)
        header_mid = extract_header_message_id(text)
        if header_mid and stem != header_mid:
            return None
        return resolved
    except (OSError, ValueError):
        return None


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
        raise ValueError(f"Invalid --range {spec!r}; expected 1-based reverse turn range X:Y (e.g. 1:3 or 4:10)")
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


def extract_header_intent(text: str) -> str:
    first_line = text.partition("\n")[0]
    if "[intent: fyi" in first_line.lower():
        return "fyi"
    return "decision"


def format_agent_message(
    body: str,
    sender: dict[str, str],
    message_id: str | None = None,
    in_reply_to: str | None = None,
    include_reply_hint: bool = False,
    intent: str = "decision",
) -> tuple[str, str]:
    """Always generate canonical written-standard header; treat body strictly as payload text."""
    text = body.strip()
    if not text:
        raise ValueError("Message body is empty")
    norm_intent = (intent or "decision").strip().lower()
    if norm_intent not in VALID_INTENTS:
        raise ValueError(f"Unsupported intent {intent!r}; expected one of {', '.join(VALID_INTENTS)}")
    msg_id = validate_message_id(message_id) if message_id else str(uuid.uuid4())
    reply_id = validate_message_id(in_reply_to) if in_reply_to else None

    from_agent = (sender.get("agent") or "unknown").strip().lower()
    from_display = AGENT_DISPLAY_NAMES.get(from_agent, from_agent.capitalize())
    from_session = sender.get("session_id", "unknown")
    host = sender.get("host", "localhost")
    header = f"{AGENT_PREFIX}{from_display} (id: {from_session}, host: {host}) [msg: {msg_id}]"
    if reply_id:
        header += f" [reply_to: {reply_id}]"
    if norm_intent == "fyi":
        header += " [intent: fyi / 无需回复]"

    lines = [header]
    if include_reply_hint and norm_intent != "fyi" and from_agent in SUPPORTED_AGENTS and from_session != "unknown":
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
    """Append metadata-only audit entry (never store message body or secrets), rotating above 10 MiB."""
    path = audit_log_path()
    try:
        raw_max = os.environ.get("AGENT_BRIDGE_AUDIT_MAX_BYTES", "").strip()
        max_bytes = int(raw_max) if raw_max else DEFAULT_AUDIT_MAX_BYTES
        if max_bytes > 0 and path.is_file() and path.stat().st_size >= max_bytes:
            rotated = path.with_name(path.name + ".1")
            path.replace(rotated)
    except OSError:
        pass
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
    """Non-blocking exclusive lock for per-message receipts (rejects concurrent duplicate retries)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("w", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def shared_state_lock(path: Path, timeout: float = 5.0):
    """Blocking exclusive lock with timeout for shared state files (chain_state, board, cache, hooks)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    deadline = time.monotonic() + max(0.05, float(timeout))
    with lock_path.open("a+", encoding="utf-8") as fh:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        delay = 0.01
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for shared state lock {lock_path} after {timeout}s") from None
                time.sleep(delay)
                delay = min(0.05, delay * 1.5)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def prune_stale_receipt_locks(max_age_seconds: int = DEFAULT_STALE_LOCK_AGE) -> int:
    """Opportunistically remove orphaned old .json.lock files in receipts_dir (at most once per hour)."""
    rdir = receipts_dir()
    marker = rdir / ".lock_prune_ts"
    now = time.time()
    try:
        if marker.is_file() and (now - marker.stat().st_mtime) < DEFAULT_LOCK_PRUNE_INTERVAL:
            return 0
        marker.write_text(f"{int(now)}\n", encoding="utf-8")
        try:
            os.chmod(marker, 0o600)
        except OSError:
            pass
    except OSError:
        return 0

    removed = 0
    cutoff = now - max(60, int(max_age_seconds))
    for lock_file in rdir.glob("*.json.lock"):
        try:
            st = lock_file.stat()
            if st.st_mtime >= cutoff:
                continue
            with lock_file.open("a+", encoding="utf-8") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    lock_file.unlink(missing_ok=True)
                    removed += 1
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            continue
    return removed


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
    try:
        prune_stale_receipt_locks()
    except Exception:
        pass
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
    strict_pairing: bool | None = None,
    max_entries: int | None = None,
    freq_warn_window: int | None = None,
    freq_warn_threshold: int | None = None,
) -> dict:
    """Track reply-chain depth and correlation; depth/TTL/rate/strict-pairing limits are opt-in (disabled by default)."""
    depth_limit = max_depth if max_depth is not None else int(os.environ.get("AGENT_BRIDGE_MAX_DEPTH", "0"))
    win_sec = window_seconds if window_seconds is not None else int(os.environ.get("AGENT_BRIDGE_WINDOW_SECONDS", "600"))
    rate_limit = max_per_window if max_per_window is not None else int(os.environ.get("AGENT_BRIDGE_RATE_LIMIT", "0"))
    chain_ttl = ttl_seconds if ttl_seconds is not None else int(os.environ.get("AGENT_BRIDGE_CHAIN_TTL", "0"))
    if strict_pairing is None:
        strict_pair = os.environ.get("AGENT_BRIDGE_STRICT_PAIRING", "0").strip().lower() in {"1", "true", "yes"}
    else:
        strict_pair = bool(strict_pairing)
    if max_entries is None:
        raw_cap = os.environ.get("AGENT_BRIDGE_CHAIN_MAX_ENTRIES", "").strip()
        cap = int(raw_cap) if raw_cap else DEFAULT_CHAIN_MAX_ENTRIES
    else:
        cap = int(max_entries)
    if freq_warn_window is None:
        raw_fw = os.environ.get("AGENT_BRIDGE_FREQ_WARN_WINDOW", "").strip()
        warn_win = int(raw_fw) if raw_fw else DEFAULT_FREQ_WARN_WINDOW
    else:
        warn_win = max(1, int(freq_warn_window))
    if freq_warn_threshold is None:
        raw_ft = os.environ.get("AGENT_BRIDGE_FREQ_WARN_THRESHOLD", "").strip()
        warn_lim = int(raw_ft) if raw_ft else DEFAULT_FREQ_WARN_THRESHOLD
    else:
        warn_lim = max(0, int(freq_warn_threshold))

    cpath = chain_state_path()
    now = time.time()
    sender_addr = f"{sender.get('agent', 'unknown')}:{sender.get('session_id', 'unknown')}"
    target_addr = f"{target_agent}:{target_session or 'new'}"
    pair_key = f"{sender_addr}->{target_addr}"

    with shared_state_lock(cpath):
        data = (
            json.loads(cpath.read_text(encoding="utf-8"))
            if cpath.exists()
            else {"messages": {}, "expired": {}, "pairs": {}, "pair_recent": {}}
        )
        messages: dict = data.setdefault("messages", {})
        expired: dict = data.setdefault("expired", {})
        pairs: dict = data.setdefault("pairs", {})
        pair_recent: dict = data.setdefault("pair_recent", {})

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
        for pk in list(pair_recent.keys()):
            recent = [t for t in pair_recent[pk] if now - float(t) <= warn_win]
            if recent:
                pair_recent[pk] = recent
            else:
                del pair_recent[pk]

        # Idempotent replay for already-recorded message_id
        if message_id in messages:
            existing = messages[message_id]
            return {
                "depth": existing["depth"],
                "chain_root": existing["chain_root"],
                "known_parent": existing.get("known_parent", True),
                "cross_party": bool(existing.get("cross_party", False)),
                "replayed": True,
            }

        depth = 0
        chain_root = message_id
        known_parent = True
        cross_party = False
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
                    if strict_pair:
                        raise RuntimeError(
                            f"reply_to {in_reply_to} pairing mismatch: expected pair "
                            f"{parent_sender} <-> {parent_target}, got {sender_addr} -> {target_addr}"
                        )
                    cross_party = True
                depth = int(parent.get("depth", 0)) + 1
                chain_root = parent.get("chain_root", in_reply_to)
            else:
                # Untracked historical message ID (e.g. sent before chain_state existed or evicted)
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

        recent_warn = pair_recent.get(pair_key, [])
        recent_warn.append(now)
        pair_recent[pair_key] = recent_warn
        high_freq_warning: str | None = None
        if warn_lim > 0 and len(recent_warn) >= warn_lim:
            mins = max(1, warn_win // 60)
            high_freq_warning = (
                f"High send frequency to {target_addr}: {len(recent_warn)} messages in last {mins}m "
                f"(threshold {warn_lim}). Consolidate updates into one document and use --intent fyi for non-decision notices."
            )

        messages[message_id] = {
            "ts": now,
            "depth": depth,
            "chain_root": chain_root,
            "in_reply_to": in_reply_to,
            "known_parent": known_parent,
            "cross_party": cross_party,
            "sender_addr": sender_addr,
            "target_addr": target_addr,
        }
        # Keep chain_state bounded without adding tombstones so old replies remain non-fatal.
        if cap > 0 and len(messages) > cap:
            ordered = sorted(messages.items(), key=lambda kv: float((kv[1] or {}).get("ts", 0)))
            to_drop = len(messages) - cap
            for old_mid, _ in ordered:
                if to_drop <= 0:
                    break
                if old_mid in {message_id, in_reply_to}:
                    continue
                del messages[old_mid]
                to_drop -= 1
        atomic_write_json(cpath, data)
        result = {
            "depth": depth,
            "chain_root": chain_root,
            "known_parent": known_parent,
            "cross_party": cross_party,
            "replayed": False,
        }
        if high_freq_warning:
            result["high_frequency_warning"] = high_freq_warning
        return result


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
    with shared_state_lock(cpath):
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
