"""Read-only local OpenCode session discovery, clean transcript reading, and archival reconciliation."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time

from .protocol import (
    AGENT_PREFIX,
    DELIVERY_AMBIGUOUS_STATUSES,
    DELIVERY_DONE_STATUSES,
    append_audit,
    atomic_write_json,
    build_history_pagination,
    check_and_record_chain_guard,
    contains_message_id_marker,
    extract_header_intent,
    has_agent_prefix,
    load_or_init_receipt,
    rebind_chain_target,
    receipt_lock,
    server_receipt_path,
    sha256_text,
    state_dir,
    utc_now,
    validate_message_id,
    validate_session_id,
)


def default_db_path() -> Path:
    override = os.environ.get("AGENT_BRIDGE_OPENCODE_DB")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "opencode" / "opencode.db"


def _semver_key(name: str) -> tuple[int, ...]:
    nums = [int(p) for p in re.findall(r"\d+", name)]
    return tuple(nums) if nums else (0,)


def find_opencode() -> str | None:
    """Locate the official local opencode CLI matching the running background service version if possible."""
    override = os.environ.get("AGENT_BRIDGE_OPENCODE_BIN")
    if override and Path(override).is_file() and os.access(override, os.X_OK):
        return override
    found = shutil.which("opencode")
    if found:
        return found

    oc_home = Path.home() / ".opencode"
    desktop_ssh = oc_home / "desktop-ssh"
    # Prefer the version matching ~/.local/state/opencode/service.json when present
    svc_json = Path.home() / ".local" / "state" / "opencode" / "service.json"
    if svc_json.is_file():
        try:
            ver = str(json.loads(svc_json.read_text(encoding="utf-8")).get("version") or "").strip()
            if ver:
                cand = desktop_ssh / ver / "opencode"
                if cand.is_file() and os.access(cand, os.X_OK):
                    return str(cand)
        except Exception:
            pass

    if desktop_ssh.is_dir():
        cands = [
            p / "opencode"
            for p in desktop_ssh.iterdir()
            if p.is_dir() and (p / "opencode").is_file() and os.access(p / "opencode", os.X_OK)
        ]
        if cands:
            cands.sort(key=lambda p: _semver_key(p.parent.name), reverse=True)
            return str(cands[0])

    native = oc_home / "native"
    if native.is_dir():
        cands = [
            p / "opencode.real"
            for p in native.iterdir()
            if p.is_dir() and (p / "opencode.real").is_file() and os.access(p / "opencode.real", os.X_OK)
        ]
        if cands:
            cands.sort(key=lambda p: _semver_key(p.parent.name), reverse=True)
            return str(cands[0])
    return None


def _format_model_arg(model_obj: object) -> str | None:
    if isinstance(model_obj, str) and model_obj.strip():
        return model_obj.strip()
    if not isinstance(model_obj, dict):
        return None
    provider = str(model_obj.get("providerID") or "").strip()
    mid = str(model_obj.get("id") or model_obj.get("modelID") or "").strip()
    variant = str(model_obj.get("variant") or "").strip()
    if not mid:
        return None
    base = f"{provider}/{mid}" if provider else mid
    return f"{base}#{variant}" if variant else base


def _child_env(session_id: str | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"):
        env.pop(key, None)
    if session_id:
        env["OPENCODE_SESSION_ID"] = session_id
    else:
        env.pop("OPENCODE_SESSION_ID", None)
    return env


def _connect_ro(db_path: Path | None = None) -> tuple[sqlite3.Connection, Path]:
    path = (db_path or default_db_path()).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"OpenCode database not found at {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn, path


def _ms_to_iso(ts_ms: int | float | None) -> str | None:
    if ts_ms is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _derive_status(row: sqlite3.Row) -> str:
    if row["time_archived"] is not None:
        return "archived"
    t_busy = row["time_busy"]
    t_idle = row["time_idle"]
    if t_busy is not None and (t_idle is None or float(t_busy) > float(t_idle)):
        return "active"
    return "idle"


def _row_to_session(row: sqlite3.Row) -> dict:
    model_raw = row["model"]
    model_obj = None
    if isinstance(model_raw, str) and model_raw.strip():
        try:
            model_obj = json.loads(model_raw)
        except json.JSONDecodeError:
            model_obj = model_raw
    sid = str(row["id"])
    return {
        "address": f"opencode:{sid}",
        "id": sid,
        "title": row["title"] or row["slug"] or "",
        "slug": row["slug"] or "",
        "cwd": row["directory"] or "",
        "status": _derive_status(row),
        "archived": row["time_archived"] is not None,
        "agent": row["agent"] or "",
        "model": model_obj,
        "createdAt": _ms_to_iso(row["time_created"]),
        "updatedAt": _ms_to_iso(row["time_updated"]),
        "updatedMs": row["time_updated"],
    }


def health(db_path: Path | None = None) -> dict:
    path = (db_path or default_db_path()).expanduser()
    if not path.is_file():
        return {"available": False, "ok": False, "db_path": str(path), "error": "database not found"}
    try:
        conn, resolved = _connect_ro(path)
        try:
            total = int(conn.execute("SELECT COUNT(*) FROM session_v2").fetchone()[0])
            active = int(conn.execute("SELECT COUNT(*) FROM session_v2 WHERE time_archived IS NULL").fetchone()[0])
        finally:
            conn.close()
        return {
            "available": True,
            "ok": True,
            "db_path": str(resolved),
            "cli": find_opencode(),
            "active_sessions": active,
            "total_sessions": total,
            "error": None,
        }
    except Exception as err:
        return {"available": True, "ok": False, "db_path": str(path), "error": str(err)}


def list_sessions(
    limit: int = 10,
    search: str | None = None,
    cwd: str | None = None,
    archived: bool | None = False,
    db_path: Path | None = None,
) -> dict:
    conn, resolved = _connect_ro(db_path)
    try:
        clauses: list[str] = []
        params: list = []
        if archived is False:
            clauses.append("time_archived IS NULL")
        elif archived is True:
            clauses.append("time_archived IS NOT NULL")
        if cwd:
            clauses.append("directory = ?")
            params.append(str(Path(cwd).expanduser().resolve()))
        if search:
            like = f"%{search.strip()}%"
            clauses.append("(title LIKE ? OR slug LIKE ? OR id LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM session_v2 {where} ORDER BY time_updated DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return {
        "agent": "opencode",
        "db_path": str(resolved),
        "sessions": [_row_to_session(r) for r in rows],
    }


def list_active_sessions(db_path: Path | None = None) -> dict:
    """Return all non-archived OpenCode sessions for liveness/archival reconciliation."""
    conn, resolved = _connect_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM session_v2 WHERE time_archived IS NULL ORDER BY time_updated DESC"
        ).fetchall()
    finally:
        conn.close()
    sessions = [_row_to_session(r) for r in rows]
    by_id = {s["id"]: s for s in sessions}
    return {
        "agent": "opencode",
        "db_path": str(resolved),
        "sessions": sessions,
        "by_id": by_id,
        "ids": set(by_id.keys()),
        "complete": True,
    }


def check_message_evidence(
    session_id: str,
    message_id: str,
    db_path: Path | None = None,
) -> dict:
    """Check OpenCode SQLite history for observed/processed evidence strictly after message_id."""
    sid = validate_session_id(session_id)
    mid = validate_message_id(message_id)
    try:
        conn, _ = _connect_ro(db_path)
    except FileNotFoundError:
        return {"observed": False, "processed": False}
    try:
        rows = conn.execute(
            "SELECT id, type, seq, data FROM session_message WHERE session_id = ? ORDER BY seq ASC",
            (sid,),
        ).fetchall()
        observed_seq = None
        observed_msg_id = None
        processed_seq = None
        assistant_msg_ids: list[str] = []
        for r in rows:
            mtype = str(r["type"])
            seq = int(r["seq"])
            if observed_seq is None:
                if mtype == "user" and contains_message_id_marker(str(r["data"] or ""), mid):
                    observed_seq = seq
                    observed_msg_id = str(r["id"])
            elif mtype == "assistant" and seq > observed_seq:
                assistant_msg_ids.append(str(r["id"]))
                if processed_seq is None:
                    processed_seq = seq
        reply_text = ""
        if assistant_msg_ids:
            placeholders = ",".join("?" for _ in assistant_msg_ids)
            parts = conn.execute(
                f"SELECT data FROM session_part WHERE message_id IN ({placeholders}) AND type = 'text' ORDER BY message_id ASC, ordinal ASC",
                assistant_msg_ids,
            ).fetchall()
            chunks = []
            for p in parts:
                try:
                    t = str(json.loads(p["data"] or "{}").get("text") or "").strip()
                    if t:
                        chunks.append(t)
                except json.JSONDecodeError:
                    continue
            reply_text = "\n\n".join(chunks)
    finally:
        conn.close()
    return {
        "message_id": mid,
        "observed": observed_seq is not None,
        "observed_seq": observed_seq,
        "observed_message_id": observed_msg_id,
        "processed": processed_seq is not None,
        "processed_seq": processed_seq,
        "reply_preview": reply_text[:1000] if reply_text else "",
    }


def find_session_by_message_id(message_id: str, db_path: Path | None = None) -> str | None:
    mid = validate_message_id(message_id)
    try:
        conn, _ = _connect_ro(db_path)
    except FileNotFoundError:
        return None
    try:
        rows = conn.execute(
            "SELECT session_id, data FROM session_message WHERE type = 'user' AND data LIKE ? ORDER BY time_created DESC LIMIT 5",
            (f"%{mid}%",),
        ).fetchall()
        for r in rows:
            if contains_message_id_marker(str(r["data"] or ""), mid):
                return str(r["session_id"])
    finally:
        conn.close()
    return None


def inspect_session(
    session_id: str,
    turns_limit: int = 3,
    full: bool = False,
    *,
    last_from: int = 1,
    last_to: int | None = None,
    all_turns: bool = False,
    include_tools: bool = False,
    message_id: str | None = None,
    db_path: Path | None = None,
) -> dict:
    sid = validate_session_id(session_id)
    conn, resolved = _connect_ro(db_path)
    try:
        row = conn.execute("SELECT * FROM session_v2 WHERE id = ?", (sid,)).fetchone()
        if row is None:
            raise RuntimeError(f"OpenCode session not found: {sid}")
        sess = _row_to_session(row)

        msg_rows = conn.execute(
            "SELECT id, type, seq, time_created, data FROM session_message "
            "WHERE session_id = ? AND type IN ('user', 'assistant') ORDER BY seq ASC",
            (sid,),
        ).fetchall()
        part_rows = conn.execute(
            "SELECT message_id, ordinal, type, data FROM session_part "
            "WHERE session_id = ? ORDER BY message_id ASC, ordinal ASC",
            (sid,),
        ).fetchall()
    finally:
        conn.close()

    parts_by_msg: dict[str, list[sqlite3.Row]] = {}
    for p in part_rows:
        parts_by_msg.setdefault(str(p["message_id"]), []).append(p)

    turns: list[dict] = []

    def _start_turn(created_at: str | None) -> dict:
        t = {"turn_index": len(turns), "created_at": created_at, "messages": []}
        turns.append(t)
        return t

    def _turn_for_input(created_at: str | None) -> dict:
        # Merge consecutive user messages sent before an assistant reply into the same turn.
        if turns and not any(m.get("role") == "assistant" for m in turns[-1]["messages"]):
            return turns[-1]
        return _start_turn(created_at)

    for m in msg_rows:
        mtype = str(m["type"])
        mid = str(m["id"])
        created_at = _ms_to_iso(m["time_created"])
        try:
            mdata = json.loads(m["data"]) if m["data"] else {}
        except json.JSONDecodeError:
            mdata = {}

        if mtype == "user":
            txt = mdata.get("text") or ((mdata.get("metadata") or {}).get("displayText")) or ""
            txt = str(txt).strip()
            if not txt:
                continue
            cur = _turn_for_input(created_at)
            cur["messages"].append(
                {"role": "user", "message_id": mid, "seq": m["seq"], "created_at": created_at, "text": txt}
            )
            continue

        if mtype == "assistant":
            cur = turns[-1] if turns else _start_turn(created_at)
            text_chunks: list[str] = []
            tool_names: list[str] = []
            for p in parts_by_msg.get(mid, []):
                ptype = str(p["type"])
                try:
                    pdata = json.loads(p["data"]) if p["data"] else {}
                except json.JSONDecodeError:
                    pdata = {}
                if ptype == "text":
                    chunk = str(pdata.get("text") or "").strip()
                    if chunk:
                        text_chunks.append(chunk)
                elif include_tools and ptype == "tool":
                    name = pdata.get("name") or pdata.get("id") or "tool"
                    tool_names.append(str(name))
            if text_chunks:
                cur["messages"].append(
                    {
                        "role": "assistant",
                        "message_id": mid,
                        "seq": m["seq"],
                        "created_at": created_at,
                        "text": "\n\n".join(text_chunks),
                    }
                )
            if include_tools and tool_names:
                cur["messages"].append(
                    {
                        "role": "tool_call",
                        "message_id": mid,
                        "seq": m["seq"],
                        "created_at": created_at,
                        "tools": tool_names,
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
    out = {
        **sess,
        "turns": output_turns,
        "history": build_history_pagination(
            f"opencode:{sid}",
            returned_turns=len(output_turns),
            last_from=eff_from,
            last_to=eff_to,
            all_turns=all_turns or eff_to is None,
            has_older=has_older,
            total_turns=total,
            from_latest_range=rev_range,
            turn_index_range=idx_range,
            source_path=str(resolved),
        ),
    }
    if message_id:
        out["message_evidence"] = check_message_evidence(sid, message_id, db_path=db_path)
    return out


def _prepare_run_log_path(message_id: str) -> Path:
    run_logs = state_dir() / "opencode-runs"
    run_logs.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(run_logs, 0o700)
    except OSError:
        pass
    log_path = run_logs / f"{message_id}.log"
    try:
        raw_days = os.environ.get("AGENT_BRIDGE_OPENCODE_LOG_RETENTION_DAYS", "").strip()
        days = int(raw_days) if raw_days else 7
        if days > 0:
            cutoff = time.time() - days * 86400
            for item in run_logs.glob("*.log"):
                if item.name == log_path.name:
                    continue
                try:
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                except OSError:
                    pass
    except Exception:
        pass
    return log_path


def send_message(
    session_id: str,
    message: str,
    message_id: str,
    sender: dict[str, str],
    *,
    in_reply_to: str | None = None,
    verify_seconds: float = 10.0,
    wait_reply: bool = False,
    reply_timeout: float = 300.0,
    db_path: Path | None = None,
) -> dict:
    """Deliver a standardized agent-bridge message to an existing OpenCode session via `opencode run --session`."""
    sid = validate_session_id(session_id)
    mid = validate_message_id(message_id)
    if not has_agent_prefix(message):
        raise ValueError(f"Message must begin with canonical prefix {AGENT_PREFIX!r}")
    oc_bin = find_opencode()
    if not oc_bin:
        raise RuntimeError("opencode CLI binary not found; set AGENT_BRIDGE_OPENCODE_BIN or install opencode")

    conn, _ = _connect_ro(db_path)
    try:
        row = conn.execute("SELECT * FROM session_v2 WHERE id = ?", (sid,)).fetchone()
        if row is None:
            raise RuntimeError(f"OpenCode session not found: {sid}")
        sess = _row_to_session(row)
    finally:
        conn.close()
    if sess.get("archived"):
        raise RuntimeError(f"OpenCode session {sid} is archived; refusing to send without explicit restore")

    rpath = server_receipt_path("opencode", mid)
    body_digest = sha256_text(message)
    with receipt_lock(rpath):
        record = load_or_init_receipt(
            rpath,
            "opencode",
            sid,
            message,
            mid,
            sender,
            operation="send",
            in_reply_to=in_reply_to,
            body_sha256=body_digest,
        )
        if record["status"] in DELIVERY_DONE_STATUSES:
            return {
                "ok": True,
                "idempotent_replay": True,
                "address": f"opencode:{sid}",
                "session_id": sid,
                "status": record["status"],
                "message_id": mid,
                "receipt": str(rpath),
            }
        if record["status"] in DELIVERY_AMBIGUOUS_STATUSES:
            ev = check_message_evidence(sid, mid, db_path=db_path)
            if ev["observed"]:
                new_status = "processed" if ev["processed"] else "observed"
                record.update(status=new_status, evidence=ev, reconciled_utc=utc_now())
                atomic_write_json(rpath, record)
                return {
                    "ok": True,
                    "reconciled": True,
                    "address": f"opencode:{sid}",
                    "session_id": sid,
                    "status": new_status,
                    "evidence": ev,
                    "message_id": mid,
                    "receipt": str(rpath),
                }
            raise RuntimeError(
                f"Previous OpenCode delivery in {rpath} is ambiguous ({record['status']}) and not yet observed; "
                "inspect target before retrying"
            )

        guard = check_and_record_chain_guard(sender, "opencode", sid, mid, in_reply_to)
        record.update(status="sending", chain_guard=guard)
        atomic_write_json(rpath, record)

        cmd = [oc_bin, "run", "--session", sid]
        model_arg = _format_model_arg(sess.get("model"))
        if model_arg:
            cmd.extend(["--model", model_arg])
        if sess.get("agent"):
            cmd.extend(["--agent", str(sess["agent"])])
        cmd.extend(["--format", "json", "--", message])

        sess_cwd = sess.get("cwd") or os.getcwd()
        if not Path(sess_cwd).is_dir():
            sess_cwd = os.getcwd()
        env = _child_env(session_id=sid)

        if wait_reply:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=sess_cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=reply_timeout,
                    check=False,
                )
            except BaseException as err:
                record.update(status="delivery_unknown", error=str(err), error_utc=utc_now())
                atomic_write_json(rpath, record)
                raise
            ev = check_message_evidence(sid, mid, db_path=db_path)
            if proc.returncode != 0 and not ev["observed"]:
                err_msg = (proc.stderr or proc.stdout).strip()[-1000:]
                record.update(status="failed", error=err_msg, error_utc=utc_now())
                atomic_write_json(rpath, record)
                raise RuntimeError(f"opencode run failed (rc={proc.returncode}): {err_msg}")
            new_status = "processed" if ev["processed"] else ("observed" if ev["observed"] else "accepted")
            record.update(status=new_status, evidence=ev, accepted_utc=utc_now())
            atomic_write_json(rpath, record)
        else:
            log_path = _prepare_run_log_path(mid)
            log_fh = open(log_path, "wb")
            try:
                os.chmod(log_path, 0o600)
            except OSError:
                pass
            try:
                child = subprocess.Popen(
                    cmd,
                    cwd=sess_cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except BaseException as err:
                log_fh.close()
                record.update(status="failed", error=str(err), error_utc=utc_now())
                atomic_write_json(rpath, record)
                raise
            log_fh.close()

            ev = check_message_evidence(sid, mid, db_path=db_path)
            deadline = time.monotonic() + max(0.0, float(verify_seconds))
            while not ev["observed"] and time.monotonic() < deadline:
                rc = child.poll()
                if rc is not None and rc != 0:
                    ev = check_message_evidence(sid, mid, db_path=db_path)
                    if not ev["observed"]:
                        err_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-1000:]
                        record.update(status="failed", error=err_tail, error_utc=utc_now())
                        atomic_write_json(rpath, record)
                        raise RuntimeError(f"opencode run exited with rc={rc}: {err_tail}")
                    break
                time.sleep(0.25)
                ev = check_message_evidence(sid, mid, db_path=db_path)

            new_status = "processed" if ev["processed"] else ("observed" if ev["observed"] else "accepted")
            record.update(
                status=new_status,
                evidence=ev,
                child_pid=child.pid,
                run_log=str(log_path),
                accepted_utc=utc_now(),
            )
            atomic_write_json(rpath, record)

    append_audit(
        {
            "action": "send",
            "sender": sender,
            "target": f"opencode:{sid}",
            "message_id": mid,
            "in_reply_to": in_reply_to,
            "intent": extract_header_intent(message),
            "chain_depth": guard.get("depth"),
            "body_sha256": body_digest,
            "status": record["status"],
            "observed": ev.get("observed", False),
            "processed": ev.get("processed", False),
            "receipt": str(rpath),
        }
    )
    result = {
        "ok": True,
        "address": f"opencode:{sid}",
        "session_id": sid,
        "status": record["status"],
        "evidence": ev,
        "message_id": mid,
        "receipt": str(rpath),
    }
    if guard.get("high_frequency_warning"):
        result["high_frequency_warning"] = guard["high_frequency_warning"]
    return result


def start_session(
    message: str,
    message_id: str,
    sender: dict[str, str],
    *,
    cwd: str | None = None,
    title: str | None = None,
    model: str | None = None,
    agent_name: str | None = None,
    in_reply_to: str | None = None,
    verify_seconds: float = 15.0,
    wait_reply: bool = False,
    reply_timeout: float = 300.0,
    db_path: Path | None = None,
) -> dict:
    """Create a new OpenCode session via `opencode run` with canonical agent-bridge framing and receipt."""
    mid = validate_message_id(message_id)
    if not has_agent_prefix(message):
        raise ValueError(f"Message must begin with canonical prefix {AGENT_PREFIX!r}")
    oc_bin = find_opencode()
    if not oc_bin:
        raise RuntimeError("opencode CLI binary not found; set AGENT_BRIDGE_OPENCODE_BIN or install opencode")

    resolved_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())
    create_params = {
        "cwd": resolved_cwd,
        "title": title or "",
        "model": model or "",
        "agent": agent_name or "",
    }
    rpath = server_receipt_path("opencode", mid)
    body_digest = sha256_text(message)

    with receipt_lock(rpath):
        record = load_or_init_receipt(
            rpath,
            "opencode",
            None,
            message,
            mid,
            sender,
            operation="start",
            in_reply_to=in_reply_to,
            create_params=create_params,
            body_sha256=body_digest,
        )
        if record["status"] in DELIVERY_DONE_STATUSES and record.get("target_session"):
            sid = str(record["target_session"])
            return {
                "ok": True,
                "idempotent_replay": True,
                "address": f"opencode:{sid}",
                "session_id": sid,
                "status": record["status"],
                "message_id": mid,
                "receipt": str(rpath),
            }
        if record["status"] in DELIVERY_AMBIGUOUS_STATUSES:
            found_sid = find_session_by_message_id(mid, db_path=db_path)
            if found_sid:
                ev = check_message_evidence(found_sid, mid, db_path=db_path)
                new_status = "processed" if ev["processed"] else "observed"
                record.update(target_session=found_sid, status=new_status, evidence=ev, reconciled_utc=utc_now())
                atomic_write_json(rpath, record)
                rebind_chain_target(mid, "opencode", found_sid)
                return {
                    "ok": True,
                    "reconciled": True,
                    "address": f"opencode:{found_sid}",
                    "session_id": found_sid,
                    "status": new_status,
                    "evidence": ev,
                    "message_id": mid,
                    "receipt": str(rpath),
                }
            raise RuntimeError(
                f"Previous OpenCode start in {rpath} is ambiguous ({record['status']}); inspect sessions before retrying"
            )

        guard = check_and_record_chain_guard(sender, "opencode", None, mid, in_reply_to)
        record.update(status="creating", chain_guard=guard, create_params=create_params)
        atomic_write_json(rpath, record)

        cmd = [oc_bin, "run"]
        if title:
            cmd.extend(["--title", title])
        if model:
            cmd.extend(["--model", model])
        if agent_name:
            cmd.extend(["--agent", agent_name])
        cmd.extend(["--format", "json", "--", message])

        env = _child_env(session_id=None)
        log_path = _prepare_run_log_path(mid)

        if wait_reply:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=resolved_cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=reply_timeout,
                    check=False,
                )
            except BaseException as err:
                record.update(status="delivery_unknown", error=str(err), error_utc=utc_now())
                atomic_write_json(rpath, record)
                raise
            sid = find_session_by_message_id(mid, db_path=db_path)
            if not sid:
                err_msg = (proc.stderr or proc.stdout).strip()[-1000:]
                record.update(status="failed", error=err_msg, error_utc=utc_now())
                atomic_write_json(rpath, record)
                raise RuntimeError(f"opencode start failed (rc={proc.returncode}): {err_msg}")
            ev = check_message_evidence(sid, mid, db_path=db_path)
            new_status = "processed" if ev["processed"] else "observed"
            record.update(target_session=sid, status=new_status, evidence=ev, accepted_utc=utc_now())
            atomic_write_json(rpath, record)
            rebind_chain_target(mid, "opencode", sid)
        else:
            log_fh = open(log_path, "wb")
            try:
                os.chmod(log_path, 0o600)
            except OSError:
                pass
            try:
                child = subprocess.Popen(
                    cmd,
                    cwd=resolved_cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except BaseException as err:
                log_fh.close()
                record.update(status="failed", error=str(err), error_utc=utc_now())
                atomic_write_json(rpath, record)
                raise
            log_fh.close()

            sid = None
            deadline = time.monotonic() + max(1.0, float(verify_seconds))
            while not sid and time.monotonic() < deadline:
                sid = find_session_by_message_id(mid, db_path=db_path)
                if sid:
                    break
                rc = child.poll()
                if rc is not None and rc != 0:
                    err_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-1000:]
                    record.update(status="failed", error=err_tail, error_utc=utc_now())
                    atomic_write_json(rpath, record)
                    raise RuntimeError(f"opencode start exited with rc={rc}: {err_tail}")
                time.sleep(0.25)

            if not sid:
                record.update(status="delivery_unknown", child_pid=child.pid, run_log=str(log_path))
                atomic_write_json(rpath, record)
                raise RuntimeError(
                    f"OpenCode session creation did not appear in DB within {verify_seconds}s; check {log_path}"
                )
            ev = check_message_evidence(sid, mid, db_path=db_path)
            new_status = "processed" if ev["processed"] else "observed"
            record.update(
                target_session=sid,
                status=new_status,
                evidence=ev,
                child_pid=child.pid,
                run_log=str(log_path),
                accepted_utc=utc_now(),
            )
            atomic_write_json(rpath, record)
            rebind_chain_target(mid, "opencode", sid)

    append_audit(
        {
            "action": "start",
            "sender": sender,
            "target": f"opencode:{sid}",
            "message_id": mid,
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
        "address": f"opencode:{sid}",
        "session_id": sid,
        "status": record["status"],
        "evidence": ev,
        "message_id": mid,
        "receipt": str(rpath),
    }
    if guard.get("high_frequency_warning"):
        result["high_frequency_warning"] = guard["high_frequency_warning"]
    return result
