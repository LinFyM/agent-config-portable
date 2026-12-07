"""Official Antigravity adapter (direct agentapi/ConversationService or via local same-UID Sidecar)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request

from .protocol import (
    DELIVERY_AMBIGUOUS_STATUSES,
    DELIVERY_DONE_STATUSES,
    append_audit,
    atomic_write_json,
    check_and_record_chain_guard,
    default_sidecar_socket,
    load_or_init_receipt,
    rebind_chain_target,
    receipt_lock,
    server_receipt_path,
    sha256_text,
    utc_now,
    validate_message_id,
    validate_session_id,
)


def has_direct_env() -> bool:
    return bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN"))


def find_agentapi() -> str | None:
    found = shutil.which("agentapi")
    if found:
        return found
    candidate = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _ls_post(method: str, payload: dict, timeout: float = 20.0) -> dict:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not token:
        raise RuntimeError("Direct Antigravity ConversationService env is not available in this process")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"ConversationService/{method} HTTP {err.code}: {detail}") from err


def _transcript_path(conversation_id: str) -> Path:
    app_data = Path(
        os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        or (Path.home() / ".gemini" / "antigravity")
    )
    return app_data / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def _iter_transcript_entries(conversation_id: str) -> list[dict]:
    transcript = _transcript_path(conversation_id)
    if not transcript.is_file():
        return []
    entries = []
    try:
        with transcript.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                entries.append({"line": idx + 1, "raw": raw, "obj": obj})
    except OSError:
        return []
    return entries


def _read_transcript_tail(conversation_id: str, limit: int = 3) -> list[dict]:
    entries = _iter_transcript_entries(conversation_id)
    out = []
    for entry in entries:
        obj = entry["obj"]
        role = obj.get("role") or obj.get("type") or ""
        text = obj.get("text") or obj.get("content") or ""
        if isinstance(text, list):
            text = "\n".join(
                p.get("text", "") for p in text if isinstance(p, dict) and p.get("text")
            )
        if isinstance(text, str) and text.strip():
            out.append({"line": entry["line"], "role": role, "text": text[:2000]})
    return out[-limit:]


def check_message_evidence(conversation_id: str, message_id: str) -> dict:
    """Check documented Antigravity transcript for observed/processed evidence strictly after message_id."""
    marker = f"[msg:{message_id}]"
    entries = _iter_transcript_entries(conversation_id)
    observed_line = None
    processed_line = None
    for entry in entries:
        if observed_line is None:
            if marker in entry["raw"]:
                observed_line = entry["line"]
        else:
            obj = entry["obj"]
            role = str(obj.get("role") or obj.get("type") or "").lower()
            if role in {"assistant", "model", "tool", "tool_call", "tool_use", "function"} or any(
                k in obj for k in ("toolCalls", "tool_calls", "assistant", "response")
            ):
                processed_line = entry["line"]
                break
    return {
        "observed": observed_line is not None,
        "observed_line": observed_line,
        "processed": processed_line is not None,
        "processed_line": processed_line,
    }


def direct_health() -> dict:
    return {
        "ok": has_direct_env() and bool(find_agentapi()),
        "transport": "direct",
        "ls_configured": has_direct_env(),
        "agentapi_available": bool(find_agentapi()),
        "pid": os.getpid(),
    }


def direct_list_conversations(
    page_size: int = 20,
    project_id: str | None = None,
    tags: list[str] | None = None,
    include_archived: bool = False,
) -> dict:
    payload: dict = {"pageSize": page_size, "includeArchived": include_archived}
    if project_id:
        payload["projectId"] = project_id
    if tags:
        payload["tags"] = tags
    res = _ls_post("ListConversations", payload)
    sessions = []
    for conv in res.get("conversations", []):
        ann = conv.get("annotations", {}) or {}
        st = conv.get("state", {}) or {}
        meta = conv.get("metadata", {}) or {}
        sessions.append(
            {
                "address": f"antigravity:{conv.get('id')}",
                "id": conv.get("id"),
                "title": ann.get("title") or st.get("summary") or "",
                "archived": bool(ann.get("archived", False)),
                "runState": st.get("runState") or "",
                "updateTime": st.get("updateTime") or "",
                "projectId": meta.get("projectId") or "",
                "tags": ann.get("tags") or meta.get("tags") or [],
            }
        )
    return {"agent": "antigravity", "sessions": sessions}


def direct_inspect_conversation(
    conversation_id: str,
    turns_limit: int = 3,
    full: bool = False,
    message_id: str | None = None,
) -> dict:
    conv_id = validate_session_id(conversation_id)
    conv = _ls_post("GetConversation", {"conversationId": conv_id})
    out = {
        "address": f"antigravity:{conv_id}",
        "id": conv.get("id", conv_id),
        "annotations": conv.get("annotations", {}),
        "metadata": conv.get("metadata", {}),
        "state": conv.get("state", {}),
    }
    if message_id:
        out["message_evidence"] = check_message_evidence(conv_id, validate_message_id(message_id))
    if full:
        out["transcript_tail"] = _read_transcript_tail(conv_id, limit=turns_limit)
    return out


def direct_start_conversation(
    message: str,
    message_id: str,
    sender: dict[str, str],
    title: str | None = None,
    project_id: str | None = None,
    model: str | None = None,
    tags: list[str] | None = None,
    in_reply_to: str | None = None,
) -> dict:
    msg_id = validate_message_id(message_id)
    resolved_project = project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID") or ""
    create_params = {
        "projectId": resolved_project,
        "title": title or "",
        "model": model or "",
        "tags": sorted(tags) if tags else [],
    }
    rpath = server_receipt_path("antigravity", msg_id)
    body_digest = sha256_text(message)

    with receipt_lock(rpath):
        record = load_or_init_receipt(
            rpath,
            "antigravity",
            None,
            message,
            msg_id,
            sender,
            operation="start",
            in_reply_to=in_reply_to,
            create_params=create_params,
            body_sha256=body_digest,
        )
        if record["status"] in DELIVERY_DONE_STATUSES:
            return {
                "ok": True,
                "idempotent_replay": True,
                "address": f"antigravity:{record.get('target_session')}",
                "conversation_id": record.get("target_session"),
                "status": record["status"],
                "message_id": msg_id,
                "receipt": str(rpath),
            }
        if record["status"] in DELIVERY_AMBIGUOUS_STATUSES:
            raise RuntimeError(
                f"Previous conversation start in {rpath} is ambiguous ({record['status']}); "
                "inspect conversations before retrying"
            )

        guard = check_and_record_chain_guard(sender, "antigravity", None, msg_id, in_reply_to)
        record.update(status="creating", chain_guard=guard, create_params=create_params)
        atomic_write_json(rpath, record)

        payload: dict = {"prompt": [{"text": message}]}
        if resolved_project:
            payload["projectId"] = resolved_project
        if title:
            payload["title"] = title
        if model:
            payload["model"] = model
        if tags:
            payload["tags"] = tags

        try:
            res = _ls_post("CreateConversation", payload)
        except BaseException as err:
            record.update(status="delivery_unknown", error=str(err), error_utc=utc_now())
            atomic_write_json(rpath, record)
            raise

        conv = res.get("conversation", {})
        conv_id = conv.get("id", "")
        if conv_id:
            rebind_chain_target(msg_id, "antigravity", conv_id)
        record.update(
            status="accepted",
            target_session=conv_id,
            accepted_utc=utc_now(),
        )
        atomic_write_json(rpath, record)

    append_audit(
        {
            "action": "start_and_send",
            "sender": sender,
            "target": f"antigravity:{conv_id}",
            "message_id": msg_id,
            "in_reply_to": in_reply_to,
            "chain_depth": guard.get("depth"),
            "body_sha256": body_digest,
            "status": record["status"],
            "receipt": str(rpath),
        }
    )
    return {
        "ok": True,
        "address": f"antigravity:{conv_id}",
        "conversation_id": conv_id,
        "status": record["status"],
        "message_id": msg_id,
        "receipt": str(rpath),
        "conversation": conv,
    }


def direct_send_message(
    conversation_id: str,
    message: str,
    message_id: str,
    sender: dict[str, str],
    title: str | None = None,
    in_reply_to: str | None = None,
    verify_seconds: float = 3.0,
) -> dict:
    conv_id = validate_session_id(conversation_id)
    msg_id = validate_message_id(message_id)
    agentapi = find_agentapi()
    if not agentapi:
        raise RuntimeError("agentapi CLI not found; cannot send message to Antigravity")
    if not has_direct_env():
        raise RuntimeError("Antigravity LS environment missing; route via Sidecar instead")

    # Verify target conversation exists before mutating.
    _ls_post("GetConversation", {"conversationId": conv_id})

    rpath = server_receipt_path("antigravity", msg_id)
    body_digest = sha256_text(message)
    with receipt_lock(rpath):
        record = load_or_init_receipt(
            rpath,
            "antigravity",
            conv_id,
            message,
            msg_id,
            sender,
            operation="send",
            in_reply_to=in_reply_to,
            body_sha256=body_digest,
        )
        if record["status"] in DELIVERY_DONE_STATUSES:
            evidence = check_message_evidence(conv_id, msg_id)
            if evidence["processed"] and record["status"] != "processed":
                record.update(status="processed", evidence=evidence, updated_utc=utc_now())
                atomic_write_json(rpath, record)
            elif evidence["observed"] and record["status"] == "accepted":
                record.update(status="observed", evidence=evidence, updated_utc=utc_now())
                atomic_write_json(rpath, record)
            return {
                "ok": True,
                "idempotent_replay": True,
                "address": f"antigravity:{conv_id}",
                "conversation_id": conv_id,
                "status": record["status"],
                "evidence": evidence,
                "message_id": msg_id,
                "receipt": str(rpath),
            }
        if record["status"] in DELIVERY_AMBIGUOUS_STATUSES:
            evidence = check_message_evidence(conv_id, msg_id)
            if evidence["observed"]:
                new_status = "processed" if evidence["processed"] else "observed"
                record.update(status=new_status, evidence=evidence, reconciled_utc=utc_now())
                atomic_write_json(rpath, record)
                return {
                    "ok": True,
                    "reconciled": True,
                    "address": f"antigravity:{conv_id}",
                    "conversation_id": conv_id,
                    "status": new_status,
                    "evidence": evidence,
                    "message_id": msg_id,
                    "receipt": str(rpath),
                }
            raise RuntimeError(
                f"Previous delivery in {rpath} is ambiguous ({record['status']}) and not yet observed "
                "in transcript; inspect target before retrying"
            )

        guard = check_and_record_chain_guard(sender, "antigravity", conv_id, msg_id, in_reply_to)
        record.update(status="sending", chain_guard=guard)
        atomic_write_json(rpath, record)

        cmd = [agentapi, "send-message"]
        if title:
            cmd.append(f"--title={title}")
        cmd.extend([conv_id, message])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        except BaseException as err:
            record.update(status="delivery_unknown", error=str(err), error_utc=utc_now())
            atomic_write_json(rpath, record)
            raise
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout).strip()
            record.update(status="failed", error=err_msg, error_utc=utc_now())
            atomic_write_json(rpath, record)
            raise RuntimeError(f"agentapi send-message failed (rc={proc.returncode}): {err_msg}")

        record.update(status="accepted", accepted_utc=utc_now())
        atomic_write_json(rpath, record)

        # Bounded observation check in target transcript (fast polling for local file flush).
        evidence = check_message_evidence(conv_id, msg_id)
        deadline = time.monotonic() + max(0.0, verify_seconds)
        while not evidence["observed"] and time.monotonic() < deadline:
            time.sleep(0.25)
            evidence = check_message_evidence(conv_id, msg_id)
        if evidence["processed"]:
            record.update(status="processed", evidence=evidence, observed_utc=utc_now(), processed_utc=utc_now())
            atomic_write_json(rpath, record)
        elif evidence["observed"]:
            record.update(status="observed", evidence=evidence, observed_utc=utc_now())
            atomic_write_json(rpath, record)

    append_audit(
        {
            "action": "send",
            "sender": sender,
            "target": f"antigravity:{conv_id}",
            "message_id": msg_id,
            "in_reply_to": in_reply_to,
            "chain_depth": guard.get("depth"),
            "body_sha256": body_digest,
            "status": record["status"],
            "observed": evidence.get("observed", False),
            "processed": evidence.get("processed", False),
            "receipt": str(rpath),
        }
    )
    return {
        "ok": True,
        "address": f"antigravity:{conv_id}",
        "conversation_id": conv_id,
        "status": record["status"],
        "evidence": evidence,
        "message_id": msg_id,
        "receipt": str(rpath),
    }


def call_sidecar(action: str, params: dict, socket_path: Path | None = None, timeout: float = 35.0) -> dict:
    sock_path = socket_path or default_sidecar_socket()
    if not sock_path.exists():
        raise RuntimeError(
            f"Antigravity sidecar bridge socket not found at {sock_path}. "
            "Ensure the 'agent-bridge' Antigravity sidecar is enabled and running."
        )
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        req = json.dumps({"action": action, "params": params}, ensure_ascii=False) + "\n"
        s.sendall(req.encode("utf-8"))
        s.shutdown(socket.SHUT_WR)
        chunks = []
        total = 0
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            total += len(buf)
            if total > 2 * 1024 * 1024:
                raise RuntimeError("Response from Antigravity sidecar exceeded 2 MiB limit")
            chunks.append(buf)
        raw = b"".join(chunks).decode("utf-8").strip()
        if not raw:
            raise RuntimeError("Empty response from Antigravity sidecar bridge")
        resp = json.loads(raw)
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or "Antigravity sidecar returned failure")
        return resp["result"]
    finally:
        s.close()


def health(socket_path: Path | None = None) -> dict:
    sock_path = socket_path or default_sidecar_socket()
    sidecar_status: dict = {"available": False, "socket": str(sock_path)}
    if sock_path.exists():
        try:
            res = call_sidecar("health", {}, socket_path=sock_path, timeout=5.0)
            sidecar_status = {"available": True, "socket": str(sock_path), **res}
        except Exception as err:
            sidecar_status = {"available": False, "socket": str(sock_path), "error": str(err)}
    direct_status = direct_health()
    return {
        "ok": bool(direct_status.get("ok") or sidecar_status.get("available")),
        "direct": direct_status,
        "sidecar": sidecar_status,
    }


def list_conversations(
    page_size: int = 20,
    project_id: str | None = None,
    tags: list[str] | None = None,
    include_archived: bool = False,
    socket_path: Path | None = None,
) -> dict:
    if has_direct_env():
        return direct_list_conversations(page_size, project_id, tags, include_archived)
    return call_sidecar(
        "list",
        {
            "page_size": page_size,
            "project_id": project_id,
            "tags": tags,
            "include_archived": include_archived,
        },
        socket_path=socket_path,
    )


def inspect_conversation(
    conversation_id: str,
    turns_limit: int = 3,
    full: bool = False,
    message_id: str | None = None,
    socket_path: Path | None = None,
) -> dict:
    if has_direct_env():
        return direct_inspect_conversation(conversation_id, turns_limit, full, message_id=message_id)
    return call_sidecar(
        "inspect",
        {
            "conversation_id": conversation_id,
            "turns_limit": turns_limit,
            "full": full,
            "message_id": message_id,
        },
        socket_path=socket_path,
    )


def check_conversation_liveness(
    conversation_id: str,
    socket_path: Path | None = None,
) -> dict:
    """Classify an Antigravity conversation as active, archived, deleted, or unknown (fail-open)."""
    conv_id = validate_session_id(conversation_id)
    try:
        info = inspect_conversation(conv_id, turns_limit=1, full=False, socket_path=socket_path)
    except Exception as err:
        msg = str(err)
        if "HTTP 404" in msg or '"not_found"' in msg or "not_found:" in msg:
            return {"id": conv_id, "state": "deleted", "alive": False}
        return {"id": conv_id, "state": "unknown", "alive": None, "warning": msg}

    ann = info.get("annotations") or {}
    st = info.get("state") or {}
    title = (ann.get("title") or st.get("summary") or "")[:100]
    run_state = st.get("runState") or ""
    updated = st.get("updateTime") or ""
    if bool(ann.get("archived", False)):
        return {
            "id": conv_id,
            "state": "archived",
            "alive": False,
            "title": title,
            "status": run_state,
            "updated": updated,
        }
    return {
        "id": conv_id,
        "state": "active",
        "alive": True,
        "title": title,
        "status": run_state,
        "updated": updated,
    }


def start_conversation(
    message: str,
    message_id: str,
    sender: dict[str, str],
    title: str | None = None,
    project_id: str | None = None,
    model: str | None = None,
    tags: list[str] | None = None,
    in_reply_to: str | None = None,
    socket_path: Path | None = None,
) -> dict:
    if has_direct_env():
        return direct_start_conversation(
            message, message_id, sender, title, project_id, model, tags, in_reply_to=in_reply_to
        )
    return call_sidecar(
        "start",
        {
            "message": message,
            "message_id": message_id,
            "sender": sender,
            "title": title,
            "project_id": project_id,
            "model": model,
            "tags": tags,
            "in_reply_to": in_reply_to,
        },
        socket_path=socket_path,
    )


def send_message(
    conversation_id: str,
    message: str,
    message_id: str,
    sender: dict[str, str],
    title: str | None = None,
    in_reply_to: str | None = None,
    verify_seconds: float = 3.0,
    socket_path: Path | None = None,
) -> dict:
    if has_direct_env():
        return direct_send_message(
            conversation_id,
            message,
            message_id,
            sender,
            title,
            in_reply_to=in_reply_to,
            verify_seconds=verify_seconds,
        )
    return call_sidecar(
        "send",
        {
            "conversation_id": conversation_id,
            "message": message,
            "message_id": message_id,
            "sender": sender,
            "title": title,
            "in_reply_to": in_reply_to,
            "verify_seconds": verify_seconds,
        },
        socket_path=socket_path,
    )
