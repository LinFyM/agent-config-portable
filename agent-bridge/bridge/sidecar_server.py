"""Antigravity Sidecar Unix-socket server exposing official agentapi & ConversationService to same-UID agents."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import struct
import sys
import threading
import traceback

from . import antigravity_adapter as agy
from .protocol import (
    AGENT_PREFIX,
    append_audit,
    default_sidecar_socket,
    has_agent_prefix,
    state_dir,
    validate_message_id,
    validate_session_id,
)


SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
MAX_REQUEST_BYTES = 1024 * 1024  # 1 MiB hard upper bound per frame


def get_peer_cred(conn: socket.socket) -> tuple[int, int, int]:
    """Return (pid, uid, gid) of the connected Unix domain socket peer on Linux."""
    creds = conn.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)


def _read_bounded_line(rfile, max_bytes: int = MAX_REQUEST_BYTES) -> bytes:
    """Read a single newline-delimited frame up to max_bytes; reject oversized frames."""
    data = rfile.readline(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Request frame exceeds {max_bytes} byte limit")
    if data and not data.endswith(b"\n") and len(data) == max_bytes:
        extra = rfile.read(1)
        if extra:
            raise ValueError(f"Request frame exceeds {max_bytes} byte limit")
    return data


def _validate_sender(raw_sender: object, peer_pid: int) -> dict[str, str]:
    if not isinstance(raw_sender, dict):
        return {"agent": "external", "session_id": f"pid-{peer_pid}", "host": socket.gethostname()}
    agent = str(raw_sender.get("agent") or "external").strip().lower()[:32]
    session_raw = str(raw_sender.get("session_id") or f"pid-{peer_pid}").strip()
    session_id = "unknown" if session_raw == "unknown" else validate_session_id(session_raw)
    host = str(raw_sender.get("host") or socket.gethostname()).strip()[:128]
    return {"agent": agent, "session_id": session_id, "host": host}


def dispatch_request(req: dict, peer_pid: int) -> dict:
    if not isinstance(req, dict):
        raise ValueError("Request payload must be a JSON object")
    action = req.get("action")
    params = req.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("Request params must be a JSON object")

    if action == "health":
        res = agy.direct_health()
        res["transport"] = "sidecar"
        return res

    if action == "list":
        page_size = max(1, min(100, int(params.get("page_size", 20))))
        return agy.direct_list_conversations(
            page_size=page_size,
            project_id=params.get("project_id"),
            tags=params.get("tags"),
            include_archived=bool(params.get("include_archived", False)),
        )

    if action == "inspect":
        conv_id = validate_session_id(str(params.get("conversation_id") or ""))
        message_id = params.get("message_id")
        if message_id:
            message_id = validate_message_id(str(message_id))
        raw_last_to = params.get("last_to")
        return agy.direct_inspect_conversation(
            conversation_id=conv_id,
            turns_limit=max(0, min(10000, int(params.get("turns_limit", 3)))),
            full=bool(params.get("full", False)),
            message_id=message_id,
            last_from=max(1, int(params.get("last_from", 1))),
            last_to=max(1, int(raw_last_to)) if raw_last_to is not None else None,
            all_turns=bool(params.get("all_turns", False)),
            include_tools=bool(params.get("include_tools", False)),
        )

    if action == "start":
        message = str(params.get("message") or "")
        if not has_agent_prefix(message):
            raise ValueError(f"Message must begin with canonical prefix {AGENT_PREFIX!r}")
        msg_id = validate_message_id(str(params.get("message_id") or ""))
        in_reply_to = params.get("in_reply_to")
        if in_reply_to:
            in_reply_to = validate_message_id(str(in_reply_to))
        sender = _validate_sender(params.get("sender"), peer_pid)
        # Receipt path is strictly server-owned; ignore any client-supplied receipt_path.
        return agy.direct_start_conversation(
            message=message,
            message_id=msg_id,
            sender=sender,
            title=params.get("title"),
            project_id=params.get("project_id"),
            model=params.get("model"),
            tags=params.get("tags"),
            in_reply_to=in_reply_to,
        )

    if action == "send":
        conv_id = validate_session_id(str(params.get("conversation_id") or ""))
        message = str(params.get("message") or "")
        if not has_agent_prefix(message):
            raise ValueError(f"Message must begin with canonical prefix {AGENT_PREFIX!r}")
        msg_id = validate_message_id(str(params.get("message_id") or ""))
        in_reply_to = params.get("in_reply_to")
        if in_reply_to:
            in_reply_to = validate_message_id(str(in_reply_to))
        sender = _validate_sender(params.get("sender"), peer_pid)
        verify_seconds = max(0.0, min(30.0, float(params.get("verify_seconds", 3.0))))
        # Receipt path is strictly server-owned; ignore any client-supplied receipt_path.
        return agy.direct_send_message(
            conversation_id=conv_id,
            message=message,
            message_id=msg_id,
            sender=sender,
            title=params.get("title"),
            in_reply_to=in_reply_to,
            verify_seconds=verify_seconds,
        )

    raise ValueError(f"Unknown action: {action!r}")


class BridgeRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        my_uid = os.getuid()
        try:
            peer_pid, peer_uid, _peer_gid = get_peer_cred(self.connection)
        except OSError as err:
            self._reply({"ok": False, "error": f"peer credential verification failed: {err}"})
            return

        if peer_uid != my_uid:
            append_audit(
                {
                    "action": "sidecar_reject_uid",
                    "peer_pid": peer_pid,
                    "peer_uid": peer_uid,
                    "expected_uid": my_uid,
                }
            )
            self._reply({"ok": False, "error": "unauthorized peer UID"})
            return

        try:
            raw = _read_bounded_line(self.rfile, MAX_REQUEST_BYTES)
            if not raw:
                return
            req = json.loads(raw.decode("utf-8"))
            result = dispatch_request(req, peer_pid)
            self._reply({"ok": True, "result": result})
        except Exception as err:
            append_audit(
                {
                    "action": "sidecar_error",
                    "peer_pid": peer_pid,
                    "error": str(err),
                }
            )
            self._reply({"ok": False, "error": str(err)})

    def _reply(self, payload: dict) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except OSError:
            pass


class ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def _is_socket_live(sock_path: Path) -> bool:
    if not sock_path.exists():
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(str(sock_path))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def acquire_instance_lock(sock_path: Path):
    """Acquire an exclusive non-blocking single-instance lock for sock_path."""
    lock_path = sock_path.with_suffix(sock_path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lock_path.parent, 0o700)
    except OSError:
        pass
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.seek(0)
        holder = fh.read().strip()
        fh.close()
        raise RuntimeError(
            f"Another agent-bridge sidecar instance already holds {lock_path} (holder={holder or 'unknown'})"
        ) from None
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


def serve(socket_path: Path | None = None, stop_event: threading.Event | None = None) -> int:
    state_dir()
    sock_path = socket_path or default_sidecar_socket()
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(sock_path.parent, 0o700)
    except OSError:
        pass

    lock_fh = acquire_instance_lock(sock_path)
    server = None
    sock_inode = None
    ev = stop_event or threading.Event()

    def _on_signal(signum, _frame):
        sys.stderr.write(f"[agent-bridge sidecar] received signal {signum}, stopping cleanly\n")
        sys.stderr.flush()
        ev.set()

    prev_term = prev_int = None
    if threading.current_thread() is threading.main_thread():
        prev_term = signal.signal(signal.SIGTERM, _on_signal)
        prev_int = signal.signal(signal.SIGINT, _on_signal)

    try:
        if sock_path.exists():
            if _is_socket_live(sock_path):
                raise RuntimeError(
                    f"Socket {sock_path} is actively accepting connections despite lock acquisition; refusing to unlink"
                )
            sock_path.unlink()

        server = ThreadingUnixStreamServer(str(sock_path), BridgeRequestHandler)
        server.timeout = 0.5
        os.chmod(sock_path, 0o600)
        sock_inode = sock_path.stat().st_ino

        health = agy.direct_health()
        sys.stderr.write(
            f"[agent-bridge sidecar] listening on {sock_path} "
            f"(pid={os.getpid()}, ls_configured={health['ls_configured']}, "
            f"agentapi_available={health['agentapi_available']})\n"
        )
        sys.stderr.flush()
        append_audit(
            {
                "action": "sidecar_start",
                "pid": os.getpid(),
                "socket": str(sock_path),
                "ls_configured": health["ls_configured"],
                "agentapi_available": health["agentapi_available"],
            }
        )

        # Poll timeout loop avoids calling blocking server.shutdown() from a signal handler.
        while not ev.is_set():
            server.handle_request()
    finally:
        if server is not None:
            server.server_close()
        try:
            if sock_inode is not None and sock_path.exists() and sock_path.stat().st_ino == sock_inode:
                sock_path.unlink()
        except OSError:
            pass
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)
        if prev_int is not None:
            signal.signal(signal.SIGINT, prev_int)
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()
        append_audit({"action": "sidecar_stop", "pid": os.getpid(), "socket": str(sock_path)})
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(serve())
    except Exception as err:
        sys.stderr.write(f"[agent-bridge sidecar] fatal: {err}\n")
        traceback.print_exc(file=sys.stderr)
        raise SystemExit(1)
