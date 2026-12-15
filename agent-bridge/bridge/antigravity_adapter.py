"""Official Antigravity adapter (direct agentapi/ConversationService or via local same-UID Sidecar)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request

from .protocol import (
    AGENT_PREFIX,
    DELIVERY_AMBIGUOUS_STATUSES,
    DELIVERY_DONE_STATUSES,
    LEGACY_AGENT_PREFIXES,
    append_audit,
    atomic_write_json,
    build_history_pagination,
    check_and_record_chain_guard,
    contains_message_id_marker,
    default_sidecar_socket,
    extract_header_intent,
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


def _transcript_full_path(conversation_id: str) -> Path:
    return _transcript_path(conversation_id).with_name("transcript_full.jsonl")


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


def _load_full_lines(full_path: Path, line_numbers: set[int]) -> dict[int, dict]:
    """Read only the exact 1-based lines needed from transcript_full.jsonl."""
    if not line_numbers or not full_path.is_file():
        return {}
    max_line = max(line_numbers)
    resolved: dict[int, dict] = {}
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, 1):
                if idx > max_line:
                    break
                if idx not in line_numbers:
                    continue
                raw = line.strip()
                if not raw:
                    continue
                try:
                    resolved[idx] = json.loads(raw)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return {}
    return resolved


def _extract_raw_content(obj: dict) -> str:
    text = obj.get("text") if obj.get("text") is not None else obj.get("content")
    if isinstance(text, list):
        text = "\n".join(
            p.get("text", "") for p in text if isinstance(p, dict) and p.get("text")
        )
    return text if isinstance(text, str) else ""


def _clean_user_input(text: str) -> str:
    cleaned = re.sub(r"\s*<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>\s*", "\n", text, flags=re.S)
    req_match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", cleaned, flags=re.S)
    if req_match:
        body = req_match.group(1).strip()
        tail = cleaned[req_match.end():].strip()
        return f"{body}\n\n{tail}".strip() if tail else body
    return cleaned.strip()


def _extract_agent_system_message(text: str) -> str | None:
    matched_prefix = next((p for p in LEGACY_AGENT_PREFIXES if p in text), None)
    if not matched_prefix:
        return None
    inner_match = re.search(r"<SYSTEM_MESSAGE>\s*(.*?)\s*</SYSTEM_MESSAGE>", text, flags=re.S)
    inner = inner_match.group(1).strip() if inner_match else text.strip()
    marker = f"content={matched_prefix}"
    pos = inner.find(marker)
    if pos != -1:
        return inner[pos + len("content="):].strip()
    pos = inner.find(matched_prefix)
    return inner[pos:].strip() if pos != -1 else inner


def _read_transcript_turns(
    conversation_id: str,
    *,
    turns_limit: int = 3,
    last_from: int = 1,
    last_to: int | None = None,
    all_turns: bool = False,
    full: bool = False,
    include_tools: bool = False,
) -> tuple[list[dict], dict]:
    """Parse Antigravity transcript into clean, untruncated conversational turns with pagination."""
    entries = _iter_transcript_entries(conversation_id)
    full_path = _transcript_full_path(conversation_id)
    transcript_str = str(_transcript_path(conversation_id)) if _transcript_path(conversation_id).is_file() else None

    # Resolve truncated content lines from transcript_full.jsonl only for entries we may emit.
    need_full_lines: set[int] = set()
    for entry in entries:
        obj = entry["obj"]
        stype = str(obj.get("type") or "").upper()
        trunc = obj.get("truncated_fields") or []
        if "content" not in trunc:
            continue
        if stype in {"USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE"} or include_tools:
            need_full_lines.add(entry["line"])
    full_overrides = _load_full_lines(full_path, need_full_lines)

    turns: list[dict] = []

    def _start_turn(created_at: str | None) -> dict:
        t = {"turn_index": len(turns), "created_at": created_at, "messages": []}
        turns.append(t)
        return t

    def _turn_for_input(created_at: str | None) -> dict:
        # Merge consecutive user/agent inputs sent before any assistant reply into the same turn.
        if turns and not any(m.get("role") == "assistant" for m in turns[-1]["messages"]):
            return turns[-1]
        return _start_turn(created_at)

    for entry in entries:
        obj = full_overrides.get(entry["line"], entry["obj"])
        source = str(obj.get("source") or "").upper()
        stype = str(obj.get("type") or "").upper()
        created_at = obj.get("created_at")
        step_index = obj.get("step_index")
        raw_text = _extract_raw_content(obj)

        if stype == "USER_INPUT" or source == "USER_EXPLICIT":
            clean = _clean_user_input(raw_text)
            if not clean:
                continue
            cur = _turn_for_input(created_at)
            cur["messages"].append(
                {"role": "user", "step_index": step_index, "created_at": created_at, "text": clean}
            )
            continue

        if stype == "SYSTEM_MESSAGE":
            agent_msg = _extract_agent_system_message(raw_text)
            if agent_msg is not None:
                cur = _turn_for_input(created_at)
                cur["messages"].append(
                    {"role": "agent_message", "step_index": step_index, "created_at": created_at, "text": agent_msg}
                )
            elif include_tools and raw_text.strip():
                cur = turns[-1] if turns else _start_turn(created_at)
                cur["messages"].append(
                    {"role": "system", "step_index": step_index, "created_at": created_at, "text": raw_text.strip()}
                )
            continue

        if stype == "PLANNER_RESPONSE":
            cur = turns[-1] if turns else _start_turn(created_at)
            if raw_text.strip():
                cur["messages"].append(
                    {"role": "assistant", "step_index": step_index, "created_at": created_at, "text": raw_text.strip()}
                )
            if include_tools and obj.get("tool_calls"):
                names = [tc.get("name") for tc in obj.get("tool_calls") or [] if isinstance(tc, dict) and tc.get("name")]
                if names:
                    cur["messages"].append(
                        {"role": "tool_call", "step_index": step_index, "created_at": created_at, "tools": names}
                    )
            continue

        if include_tools and stype in {"GENERIC", "ERROR_MESSAGE"}:
            txt = raw_text.strip() or str(obj.get("error") or "").strip()
            if txt:
                cur = turns[-1] if turns else _start_turn(created_at)
                cur["messages"].append(
                    {
                        "role": "tool_output" if stype == "GENERIC" else "error",
                        "step_index": step_index,
                        "created_at": created_at,
                        "text": txt,
                    }
                )

    total = len(turns)
    eff_from = max(1, int(last_from))
    eff_to = int(last_to) if last_to is not None else (eff_from + int(turns_limit) - 1 if turns_limit > 0 else None)
    if eff_to is not None and eff_to < eff_from:
        eff_from, eff_to = eff_to, eff_from
    if all_turns or eff_to is None:
        start, end = 0, total
    else:
        end = max(0, total - (eff_from - 1))
        start = max(0, total - eff_to)
    selected = turns[start:end]
    has_older = start > 0

    output_turns = []
    for t in selected:
        item = {
            "turn_index": t["turn_index"],
            "from_latest": total - t["turn_index"],
            "created_at": t["created_at"],
            "message_count": len(t["messages"]),
            "roles": [m["role"] for m in t["messages"]],
        }
        if full:
            item["messages"] = t["messages"]
        output_turns.append(item)

    idx_range = [selected[0]["turn_index"], selected[-1]["turn_index"]] if selected else None
    rev_range = [output_turns[-1]["from_latest"], output_turns[0]["from_latest"]] if output_turns else None
    history = build_history_pagination(
        f"antigravity:{conversation_id}",
        returned_turns=len(output_turns),
        last_from=eff_from,
        last_to=eff_to,
        all_turns=all_turns or eff_to is None,
        has_older=has_older,
        total_turns=total,
        from_latest_range=rev_range,
        turn_index_range=idx_range,
        source_path=transcript_str,
    )
    return output_turns, history


def check_message_evidence(conversation_id: str, message_id: str) -> dict:
    """Check documented Antigravity transcript for observed/processed evidence strictly after message_id."""
    entries = _iter_transcript_entries(conversation_id)
    observed_line = None
    processed_line = None
    for entry in entries:
        if observed_line is None:
            if contains_message_id_marker(entry["raw"], message_id):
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
    *,
    last_from: int = 1,
    last_to: int | None = None,
    all_turns: bool = False,
    include_tools: bool = False,
) -> dict:
    conv_id = validate_session_id(conversation_id)
    conv = _ls_post("GetConversation", {"conversationId": conv_id})
    turns, history = _read_transcript_turns(
        conv_id,
        turns_limit=turns_limit,
        last_from=last_from,
        last_to=last_to,
        all_turns=all_turns,
        full=full,
        include_tools=include_tools,
    )
    out = {
        "address": f"antigravity:{conv_id}",
        "id": conv.get("id", conv_id),
        "annotations": conv.get("annotations", {}),
        "metadata": conv.get("metadata", {}),
        "state": conv.get("state", {}),
        "turns": turns,
        "history": history,
    }
    if message_id:
        out["message_evidence"] = check_message_evidence(conv_id, validate_message_id(message_id))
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
            "intent": extract_header_intent(message),
            "chain_depth": guard.get("depth"),
            "body_sha256": body_digest,
            "status": record["status"],
            "receipt": str(rpath),
        }
    )
    result = {
        "ok": True,
        "address": f"antigravity:{conv_id}",
        "conversation_id": conv_id,
        "status": record["status"],
        "message_id": msg_id,
        "receipt": str(rpath),
        "conversation": conv,
    }
    if guard.get("high_frequency_warning"):
        result["high_frequency_warning"] = guard["high_frequency_warning"]
    return result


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
            "intent": extract_header_intent(message),
            "chain_depth": guard.get("depth"),
            "body_sha256": body_digest,
            "status": record["status"],
            "observed": evidence.get("observed", False),
            "processed": evidence.get("processed", False),
            "receipt": str(rpath),
        }
    )
    result = {
        "ok": True,
        "address": f"antigravity:{conv_id}",
        "conversation_id": conv_id,
        "status": record["status"],
        "evidence": evidence,
        "message_id": msg_id,
        "receipt": str(rpath),
    }
    if guard.get("high_frequency_warning"):
        result["high_frequency_warning"] = guard["high_frequency_warning"]
    return result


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
            if total > 16 * 1024 * 1024:
                raise RuntimeError("Response from Antigravity sidecar exceeded 16 MiB limit")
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
    *,
    last_from: int = 1,
    last_to: int | None = None,
    all_turns: bool = False,
    include_tools: bool = False,
) -> dict:
    if has_direct_env():
        return direct_inspect_conversation(
            conversation_id,
            turns_limit,
            full,
            message_id=message_id,
            last_from=last_from,
            last_to=last_to,
            all_turns=all_turns,
            include_tools=include_tools,
        )
    return call_sidecar(
        "inspect",
        {
            "conversation_id": conversation_id,
            "turns_limit": turns_limit,
            "full": full,
            "message_id": message_id,
            "last_from": last_from,
            "last_to": last_to,
            "all_turns": all_turns,
            "include_tools": include_tools,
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
