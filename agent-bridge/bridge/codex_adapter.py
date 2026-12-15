"""Official Codex app-server Unix WebSocket JSON-RPC adapter."""
from __future__ import annotations

from collections import deque
import json
from pathlib import Path
import socket
import subprocess
import time
from tempfile import TemporaryDirectory

from .protocol import (
    AGENT_PREFIX,
    DELIVERY_AMBIGUOUS_STATUSES,
    append_audit,
    atomic_write_json,
    build_history_pagination,
    build_offloaded_stub,
    check_and_record_chain_guard,
    codex_offload_threshold,
    extract_header_intent,
    extract_header_message_id,
    extract_offloaded_message_path,
    load_or_init_receipt,
    rebind_chain_target,
    receipt_lock,
    server_receipt_path,
    sha256_text,
    split_framed_message,
    utc_now,
    validate_message_id,
    validate_session_id,
    write_offloaded_message,
)

ACCEPTED_STATUSES = {"accepted", "observed", "processed"}
LEGACY_ACCEPTED_STATUSES = {"started", "steered", "processing_verified"}
SETTINGS_FIELDS = ("model", "modelProvider", "reasoningEffort", "cwd", "approvalPolicy", "serviceTier")
REJECTED_RPC_CODES = {-32700, -32600, -32601, -32602}


class CodexRPCError(RuntimeError):
    def __init__(self, method: str, error: dict):
        super().__init__(f"{method}: {error}")
        self.method = method
        self.error = error


def discover_codex_daemon(explicit_socket: str | None = None) -> dict:
    if explicit_socket:
        sock = Path(explicit_socket)
        return {
            "ok": sock.exists(),
            "status": "running" if sock.exists() else "missing",
            "socketPath": str(sock),
            "source": "explicit",
        }
    try:
        proc = subprocess.run(
            ["codex", "app-server", "daemon", "version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except FileNotFoundError:
        return {"ok": False, "status": "codex_cli_missing", "error": "codex CLI not found on PATH"}
    if proc.returncode != 0:
        return {
            "ok": False,
            "status": "daemon_query_failed",
            "error": (proc.stderr or proc.stdout).strip(),
        }
    info = json.loads(proc.stdout)
    sock = Path(info.get("socketPath", ""))
    info["ok"] = info.get("status") == "running" and bool(info.get("socketPath")) and sock.exists()
    return info


class CodexRPCClient:
    """Single WebSocket JSON-RPC session to the existing local Codex app-server daemon."""

    def __init__(self, socket_path: str | Path, client_name: str = "agent_bridge"):
        import websocket

        self._websocket = websocket
        transport = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        transport.settimeout(10)
        try:
            transport.connect(str(socket_path))
            self.ws = websocket.create_connection(
                "ws://localhost",
                socket=transport,
                suppress_origin=True,
                timeout=10,
            )
        except BaseException:
            transport.close()
            raise
        self.sequence = 0
        self.notifications: deque[dict] = deque()
        try:
            self.rpc(
                "initialize",
                {
                    "clientInfo": {"name": client_name, "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self.ws.send(json.dumps({"method": "initialized", "params": {}}))
        except BaseException:
            self.ws.close()
            raise

    def __enter__(self) -> "CodexRPCClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def receive(self, deadline: float) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Codex response deadline exceeded; inspect receipt before resending")
        self.ws.settimeout(remaining)
        try:
            return json.loads(self.ws.recv())
        except self._websocket.WebSocketTimeoutException as err:
            raise TimeoutError("Codex response deadline exceeded") from err
        except self._websocket.WebSocketConnectionClosedException as err:
            raise ConnectionError("Codex app-server connection closed") from err

    def rpc(self, method: str, params: dict, timeout: float = 30.0) -> dict:
        self.sequence += 1
        request_id = self.sequence
        try:
            self.ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
        except self._websocket.WebSocketConnectionClosedException as err:
            raise ConnectionError("Codex app-server connection closed") from err
        deadline = time.monotonic() + timeout
        while True:
            response = self.receive(deadline)
            if response.get("id") == request_id and ("result" in response or "error" in response):
                if "error" in response:
                    raise CodexRPCError(method, response["error"])
                return response["result"]
            self.notifications.append(response)

    def next_event(self, deadline: float) -> dict:
        if self.notifications:
            return self.notifications.popleft()
        return self.receive(deadline)

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _extract_item_text(item: dict) -> str:
    kind = item.get("type")
    if kind == "agentMessage":
        return item.get("text") or ""
    if kind == "userMessage":
        parts = []
        for entry in item.get("content", []):
            if entry.get("type") == "text" and entry.get("text"):
                parts.append(entry["text"])
        return "\n".join(parts)
    return ""


def _matches_user_item(item: dict, message_id: str, message: str | None) -> bool:
    if item.get("type") != "userMessage":
        return False
    if item.get("clientId") == message_id:
        return True
    text = _extract_item_text(item)
    if message is not None:
        if text == message:
            return True
        if extract_header_message_id(text) == message_id:
            off_text = extract_offloaded_message_path(text)
            off_msg = extract_offloaded_message_path(message)
            if off_text is not None and off_text == off_msg:
                return True
        return False
    return extract_header_message_id(text) == message_id


def _actual_activity(item: dict) -> bool:
    kind = item.get("type")
    return (
        (kind == "agentMessage" and bool((item.get("text") or "").strip()))
        or (kind == "reasoning" and any(
            isinstance(part, str) and part.strip()
            for field in ("summary", "content") for part in (item.get(field) or [])
        ))
        or kind in {"commandExecution", "mcpToolCall", "fileChange", "dynamicToolCall", "webSearch"}
    )


def _latest_turns(client: CodexRPCClient, thread_id: str, limit: int = 1, full: bool = False) -> list[dict]:
    return client.rpc(
        "thread/turns/list",
        {"threadId": thread_id, "limit": limit, "itemsView": "full" if full else "summary"},
    ).get("data", [])


def _message_evidence(
    turns: list[dict],
    message_id: str,
    message: str | None = None,
    turn_id: str | None = None,
) -> tuple[dict, str]:
    for turn in turns:
        if turn_id is not None and turn.get("id") != turn_id:
            continue
        items = turn.get("items", [])
        for index, item in enumerate(items):
            if not _matches_user_item(item, message_id, message):
                continue
            later_items = items[index + 1:]
            evidence = {
                "message_id": message_id,
                "turn_id": turn["id"],
                "turn_status": turn.get("status"),
                "user_item_id": item.get("id"),
                "observed": True,
                "processed": any(_actual_activity(later) for later in later_items),
            }
            reply = "\n\n".join(
                later["text"] for later in later_items
                if later.get("type") == "agentMessage" and later.get("text")
            ).strip()
            return evidence, reply
    return {"message_id": message_id, "observed": False, "processed": False}, ""


def _save(path: Path, record: dict, **fields) -> None:
    updated = {**record, **fields}
    atomic_write_json(path, updated)
    record.update(fields)


def _refresh_delivery(client: CodexRPCClient, path: Path, record: dict, message: str) -> tuple[dict, str]:
    turns = _latest_turns(client, record["target_session"], limit=3, full=True)
    evidence, reply = _message_evidence(
        turns, record["message_id"], message, record.get("turn_id") or record.get("expected_turn_id")
    )
    status = "processed" if evidence["processed"] else "observed"
    if evidence["observed"] and record["status"] not in {status, "processed"}:
        _save(
            path, record, status=status, turn_id=evidence["turn_id"],
            observed_utc=record.get("observed_utc") or utc_now(),
            processed_utc=(record.get("processed_utc") or utc_now()) if status == "processed" else None,
            user_item_id=evidence["user_item_id"],
        )
    return evidence, reply


def _verify_delivery(
    client: CodexRPCClient,
    path: Path,
    record: dict,
    message: str,
    verify_seconds: float,
    wait_reply: bool,
    reply_timeout: float,
) -> str | None:
    """Use WebSocket events to trigger checks of ordered turn items."""
    deadline = time.monotonic() + (reply_timeout if wait_reply else verify_seconds)
    try:
        evidence, reply = _refresh_delivery(client, path, record, message)
        while time.monotonic() < deadline:
            if evidence.get("turn_status") in {"completed", "failed", "interrupted"}:
                break
            if evidence["processed"] and not wait_reply:
                break
            event = client.next_event(deadline)
            params = event.get("params", {})
            turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
            if params.get("threadId") != record["target_session"] or turn_id != record["turn_id"]:
                continue
            if event.get("method") in {"item/started", "item/completed", "turn/completed"}:
                evidence, reply = _refresh_delivery(client, path, record, message)
                if event["method"] == "turn/completed":
                    break
    except (TimeoutError, OSError):
        # One read-only fallback for missing events. The original receipt still owns delivery.
        try:
            evidence, reply = _refresh_delivery(client, path, record, message)
        except (CodexRPCError, OSError):
            if not wait_reply:
                return None
            raise TimeoutError(f"Could not verify the accepted Codex message; see {path}") from None

    if wait_reply:
        status = evidence.get("turn_status")
        if status == "completed":
            return reply
        if status in {"failed", "interrupted"}:
            raise RuntimeError(f"Codex turn {record['turn_id']} {status}; see {path}")
        raise TimeoutError(f"Codex reply was not verified by the deadline; see {path}")
    return None


def _active_turn_id(client: CodexRPCClient, thread_id: str) -> str | None:
    try:
        turns = _latest_turns(client, thread_id)
    except CodexRPCError as err:
        # App-server creates an idle thread before it creates its initial rollout.
        expected = f"thread {thread_id} is not materialized yet; thread/turns/list is unavailable before first user message"
        if err.error.get("code") == -32600 and err.error.get("message") == expected:
            return None
        raise
    if turns and turns[0].get("status") == "inProgress":
        return turns[0]["id"]
    return None


def _route_send(
    client: CodexRPCClient,
    path: Path,
    record: dict,
    message: str,
    mode: str,
    effort: str | None = None,
) -> None:
    thread_id = record["target_session"]
    active_turn_id = _active_turn_id(client, thread_id)
    turn_input = [{"type": "text", "text": message}]
    for attempt in range(2):
        if active_turn_id is None and mode == "steer":
            raise RuntimeError(f"Codex thread {thread_id} has no active turn for --mode steer")
        if active_turn_id is not None and mode == "start":
            raise RuntimeError(f"Codex thread {thread_id} has an active turn; --mode start requires an idle thread")

        route = "steer" if active_turn_id is not None else "start"
        _save(path, record, status="sending", route=route, expected_turn_id=active_turn_id)
        params = {"threadId": thread_id, "input": turn_input}
        if route == "steer":
            params["expectedTurnId"] = active_turn_id
        else:
            params["clientUserMessageId"] = record["message_id"]
            if effort:
                params["effort"] = effort

        try:
            result = client.rpc(f"turn/{route}", params)
        except CodexRPCError as err:
            if err.error.get("code") != -32600 or attempt:
                raise
            _save(path, record, status="failed", rpc_error_code=-32600)
            current = _active_turn_id(client, thread_id)
            if current == active_turn_id:
                raise
            active_turn_id = current
            continue

        turn_id = result["turnId"] if route == "steer" else result["turn"]["id"]
        _save(
            path,
            record,
            status="accepted",
            turn_id=turn_id,
            accepted_utc=utc_now(),
            rpc_error_code=None,
            error_type=None,
            error_utc=None,
        )
        return


def list_threads(
    limit: int = 10,
    search: str | None = None,
    cwd: str | None = None,
    archived: bool | None = None,
    use_state_db_only: bool = True,
    socket_path: str | None = None,
) -> dict:
    daemon = discover_codex_daemon(socket_path)
    if not daemon.get("ok"):
        raise RuntimeError(f"Codex daemon unavailable: {daemon}")
    params: dict = {
        "limit": limit,
        "sortKey": "updated_at",
        "sortDirection": "desc",
        "useStateDbOnly": bool(use_state_db_only),
    }
    if search:
        params["searchTerm"] = search
    if cwd:
        params["cwd"] = cwd
    if archived is not None:
        params["archived"] = archived
    with CodexRPCClient(daemon["socketPath"]) as client:
        res = client.rpc("thread/list", params)
    threads = []
    for th in res.get("data", []):
        threads.append(
            {
                "address": f"codex:{th.get('id')}",
                "id": th.get("id"),
                "name": th.get("name") or "",
                "preview": (th.get("preview") or "")[:140],
                "cwd": th.get("cwd") or "",
                "status": th.get("status"),
                "updatedAt": th.get("updatedAt"),
            }
        )
    return {"agent": "codex", "daemonVersion": daemon.get("appServerVersion"), "sessions": threads}


def list_active_threads(
    socket_path: str | None = None,
    page_size: int = 100,
    max_pages: int = 10,
) -> dict:
    """Paginate all non-archived Codex threads for liveness/archival reconciliation."""
    daemon = discover_codex_daemon(socket_path)
    if not daemon.get("ok"):
        raise RuntimeError(f"Codex daemon unavailable: {daemon}")
    sessions: list[dict] = []
    by_id: dict[str, dict] = {}
    cursor: str | None = None
    complete = False
    with CodexRPCClient(daemon["socketPath"]) as client:
        for _ in range(max(1, int(max_pages))):
            params: dict = {
                "limit": max(1, min(200, int(page_size))),
                "archived": False,
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "useStateDbOnly": True,
            }
            if cursor:
                params["cursor"] = cursor
            res = client.rpc("thread/list", params)
            for th in res.get("data", []):
                tid = th.get("id")
                if not tid or tid in by_id:
                    continue
                entry = {
                    "address": f"codex:{tid}",
                    "id": tid,
                    "name": th.get("name") or "",
                    "preview": (th.get("preview") or "")[:140],
                    "cwd": th.get("cwd") or "",
                    "status": th.get("status"),
                    "updatedAt": th.get("updatedAt"),
                }
                sessions.append(entry)
                by_id[tid] = entry
            cursor = res.get("nextCursor")
            if not cursor:
                complete = True
                break
    return {
        "agent": "codex",
        "daemonVersion": daemon.get("appServerVersion"),
        "sessions": sessions,
        "by_id": by_id,
        "ids": set(by_id.keys()),
        "complete": complete,
    }


def _fetch_turns_window(
    client: CodexRPCClient,
    thread_id: str,
    *,
    turns_limit: int = 3,
    last_from: int = 1,
    last_to: int | None = None,
    all_turns: bool = False,
    full: bool = False,
) -> tuple[list[tuple[int, dict]], bool]:
    """Fetch 1-based reverse turn range [last_from, last_to] via thread/turns/list (newest-first).

    Returns (chronological list of (from_latest, turn_dict), has_older).
    """
    items_view = "full" if full else "summary"
    eff_from = max(1, int(last_from))
    eff_to = int(last_to) if last_to is not None else (eff_from + int(turns_limit) - 1 if turns_limit > 0 else None)
    if eff_to is not None and eff_to < eff_from:
        eff_from, eff_to = eff_to, eff_from

    if eff_from == 1 and not all_turns and eff_to is not None:
        res = client.rpc(
            "thread/turns/list",
            {"threadId": thread_id, "limit": eff_to, "itemsView": items_view},
        )
        data = list(res.get("data", []))
        has_older = bool(res.get("nextCursor"))
        numbered = [(idx + 1, t) for idx, t in enumerate(data)]
        return list(reversed(numbered)), has_older

    needed = None if (all_turns or eff_to is None) else eff_to
    collected: list[dict] = []
    cursor: str | None = None
    for _ in range(50):
        page_limit = 50 if needed is None else min(50, max(1, needed - len(collected)))
        params: dict = {"threadId": thread_id, "limit": page_limit, "itemsView": items_view}
        if cursor:
            params["cursor"] = cursor
        res = client.rpc("thread/turns/list", params)
        batch = list(res.get("data", []))
        collected.extend(batch)
        cursor = res.get("nextCursor")
        if not cursor or not batch:
            break
        if needed is not None and len(collected) >= needed:
            break

    start_idx = eff_from - 1
    if all_turns or eff_to is None:
        sliced = [(start_idx + i + 1, t) for i, t in enumerate(collected[start_idx:])]
        has_older = bool(cursor)
    else:
        sliced = [(start_idx + i + 1, t) for i, t in enumerate(collected[start_idx:eff_to])]
        has_older = len(collected) > eff_to or bool(cursor)
    return list(reversed(sliced)), has_older


def inspect_thread(
    thread_id: str,
    turns_limit: int = 3,
    full: bool = False,
    socket_path: str | None = None,
    message_id: str | None = None,
    *,
    last_from: int = 1,
    last_to: int | None = None,
    all_turns: bool = False,
    include_tools: bool = False,
) -> dict:
    thread_id = validate_session_id(thread_id)
    if message_id is not None:
        message_id = validate_message_id(message_id)
    eff_from = max(1, int(last_from))
    eff_to = int(last_to) if last_to is not None else (eff_from + int(turns_limit) - 1 if turns_limit > 0 else None)
    if eff_to is not None and eff_to < eff_from:
        eff_from, eff_to = eff_to, eff_from
    daemon = discover_codex_daemon(socket_path)
    if not daemon.get("ok"):
        raise RuntimeError(f"Codex daemon unavailable: {daemon}")
    with CodexRPCClient(daemon["socketPath"]) as client:
        thread = client.rpc("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
        numbered_turns, has_older = _fetch_turns_window(
            client,
            thread_id,
            turns_limit=turns_limit,
            last_from=eff_from,
            last_to=eff_to,
            all_turns=all_turns,
            full=full or message_id is not None,
        )
    parsed_turns = []
    raw_turns = []
    for from_latest, turn in numbered_turns:
        raw_turns.append(turn)
        entry = {
            "id": turn.get("id"),
            "from_latest": from_latest,
            "status": turn.get("status"),
            "error": turn.get("error"),
        }
        if full:
            msgs = []
            for item in turn.get("items", []):
                kind = item.get("type")
                txt = _extract_item_text(item)
                if txt:
                    role = "user" if kind == "userMessage" else "assistant"
                    msg_entry: dict = {"role": role, "type": kind, "text": txt}
                    if kind == "userMessage":
                        offload_path = extract_offloaded_message_path(txt)
                        if offload_path is not None:
                            msg_entry["offloaded"] = True
                            msg_entry["payload_file"] = str(offload_path)
                            if offload_path.is_file():
                                msg_entry["text"] = offload_path.read_text(encoding="utf-8", errors="replace").rstrip("\n")
                            else:
                                msg_entry["payload_missing"] = True
                    msgs.append(msg_entry)
                elif include_tools and kind not in {"userMessage", "agentMessage", "reasoning"}:
                    summary = item.get("command") or item.get("tool") or item.get("name") or kind
                    msgs.append({"role": "tool", "type": kind, "summary": str(summary)[:300]})
            entry["messages"] = msgs
        parsed_turns.append(entry)
    rev_range = [parsed_turns[-1]["from_latest"], parsed_turns[0]["from_latest"]] if parsed_turns else None
    result = {
        "address": f"codex:{thread_id}",
        "id": thread.get("id"),
        "name": thread.get("name") or "",
        "cwd": thread.get("cwd") or "",
        "status": thread.get("status"),
        "turns": parsed_turns,
        "history": build_history_pagination(
            f"codex:{thread_id}",
            returned_turns=len(parsed_turns),
            last_from=eff_from,
            last_to=eff_to,
            all_turns=all_turns or eff_to is None,
            has_older=has_older,
            from_latest_range=rev_range,
            source_path=thread.get("path") or None,
        ),
    }
    if message_id is not None:
        result["message_evidence"], _ = _message_evidence(raw_turns, message_id)
    return result


def _bind_receipt_alias(path: Path, alias: Path, adopt_legacy: bool) -> None:
    """Expose the canonical receipt at a caller-selected local path."""
    alias.parent.mkdir(parents=True, exist_ok=True)
    if adopt_legacy:
        # The caller has already validated this legacy file and adopted its contents.
        with TemporaryDirectory(prefix=".agent-bridge-receipt-", dir=alias.parent) as directory:
            link = Path(directory) / "receipt"
            link.symlink_to(path)
            link.replace(alias)
    else:
        alias.symlink_to(path)


def _load_delivery(
    path: Path,
    alias: Path,
    thread_id: str | None,
    message: str,
    message_id: str,
    sender: dict[str, str],
    in_reply_to: str | None,
    create_params: dict | None,
) -> dict:
    operation = "start" if create_params is not None else "send"
    separate_path = alias.resolve() != path
    if separate_path and alias.parent.resolve() == path.parent:
        raise ValueError("Custom receipt aliases must be outside the canonical receipts directory")
    if separate_path and alias.is_symlink():
        raise RuntimeError(f"Receipt alias {alias} points to a different message")
    source = alias if separate_path and alias.exists() else path
    if source != path and path.exists():
        if json.loads(source.read_text(encoding="utf-8")) != json.loads(path.read_text(encoding="utf-8")):
            raise RuntimeError(f"Receipt {alias} conflicts with the canonical receipt {path}")

    record = load_or_init_receipt(
        source, "codex", thread_id, message, message_id, sender,
        operation=operation, in_reply_to=in_reply_to, create_params=create_params,
    )
    if record.get("message_id") != message_id:
        raise RuntimeError(f"Receipt {source} belongs to a different message ID")
    if source != path and not path.exists():
        atomic_write_json(path, record)
    if separate_path:
        _bind_receipt_alias(path, alias, adopt_legacy=source != path)
    if record["status"] in LEGACY_ACCEPTED_STATUSES:
        _save(path, record, status="accepted", processing_verified=False)
    return record


def _prepare_thread(client: CodexRPCClient, path: Path, record: dict, create_params: dict | None) -> None:
    if record["target_session"]:
        resumed = client.rpc("thread/resume", {"threadId": record["target_session"], "excludeTurns": True})
        _save(path, record, resumed_settings={key: resumed.get(key) for key in SETTINGS_FIELDS}, settings_overrides=[])
    else:
        settings = {key: create_params[key] for key in ("cwd", "model") if create_params.get(key)}
        if create_params.get("effort"):
            settings["config"] = {"model_reasoning_effort": create_params["effort"]}
        _save(path, record, status="creating")
        started = client.rpc("thread/start", settings)
        rebind_chain_target(record["message_id"], "codex", started["thread"]["id"])
        _save(
            path, record, status="new", target_session=started["thread"]["id"], created_new_thread=True,
            thread_settings={key: started.get(key) for key in SETTINGS_FIELDS},
        )
    if create_params and create_params.get("title") and not record.get("title_set"):
        client.rpc("thread/name/set", {"threadId": record["target_session"], "name": create_params["title"]})
        _save(path, record, title_set=True)


def _deliver_new(
    client: CodexRPCClient,
    path: Path,
    record: dict,
    message: str,
    mode: str,
    create_params: dict | None,
) -> None:
    try:
        chain = check_and_record_chain_guard(
            record["sender"], "codex", record["target_session"] or None,
            record["message_id"], record.get("in_reply_to"),
        )
        _save(path, record, chain=chain)
        _prepare_thread(client, path, record, create_params)
        _route_send(client, path, record, message, mode, (create_params or {}).get("effort"))
    except (Exception, KeyboardInterrupt) as err:
        code = err.error.get("code") if isinstance(err, CodexRPCError) else None
        ambiguous = record["status"] in DELIVERY_AMBIGUOUS_STATUSES and code not in REJECTED_RPC_CODES
        _save(path, record, status="delivery_unknown" if ambiguous else "failed",
              error_type=type(err).__name__, rpc_error_code=code, error_utc=utc_now())
        raise


def _delivery_result(
    record: dict, alias: Path, replay: bool, reply: str | None, wait_reply: bool,
) -> dict:
    result = {
        "ok": True,
        "address": f"codex:{record['target_session']}",
        "thread_id": record["target_session"],
        "turn_id": record.get("turn_id"),
        "route": record.get("route"),
        "status": record["status"],
        "processing_verified": record["status"] == "processed",
        "message_id": record["message_id"],
        "receipt": str(alias),
    }
    if replay:
        result["idempotent_replay"] = True
    if record.get("payload_offloaded"):
        result["payload_offloaded"] = True
        result["payload_file"] = record.get("payload_file")
        if record.get("payload_chars") is not None:
            result["payload_chars"] = record["payload_chars"]
    for key in ("thread_settings", "resumed_settings"):
        if key in record:
            result[key] = record[key]
    warn = (record.get("chain") or {}).get("high_frequency_warning")
    if warn:
        result["high_frequency_warning"] = warn
    if wait_reply:
        result["reply"] = reply
    return result


def _prepare_delivery_message(
    path: Path,
    record: dict,
    full_message: str,
    message_id: str,
    *,
    inline: bool = False,
    offload_threshold: int | None = None,
    summary: str | None = None,
) -> str:
    """Offload long Codex payloads to local files so Codex compaction does not retain full bodies forever."""
    if record.get("payload_offloaded") and record.get("payload_file"):
        payload_path = Path(record["payload_file"])
        if not payload_path.is_file():
            payload_path = write_offloaded_message(message_id, full_message)
        stub, _ = build_offloaded_stub(full_message, payload_path, summary=summary)
        return stub

    threshold = codex_offload_threshold(offload_threshold, inline=inline)
    _, body = split_framed_message(full_message)
    if threshold > 0 and len(body) > threshold:
        payload_path = write_offloaded_message(message_id, full_message)
        stub, body_chars = build_offloaded_stub(full_message, payload_path, summary=summary)
        _save(
            path,
            record,
            payload_offloaded=True,
            payload_file=str(payload_path),
            payload_chars=body_chars,
        )
        return stub
    return full_message


def _deliver(
    thread_id: str | None,
    message: str,
    message_id: str,
    sender: dict[str, str],
    *,
    mode: str,
    verify_seconds: float,
    wait_reply: bool,
    reply_timeout: float,
    receipt_path: Path | None,
    socket_path: str | None,
    in_reply_to: str | None,
    create_params: dict | None = None,
    inline: bool = False,
    offload_threshold: int | None = None,
    summary: str | None = None,
) -> dict:
    message_id = validate_message_id(message_id)
    if in_reply_to is not None:
        in_reply_to = validate_message_id(in_reply_to)
    path = server_receipt_path("codex", message_id)
    alias = receipt_path or path
    with receipt_lock(path):
        record = _load_delivery(path, alias, thread_id, message, message_id, sender, in_reply_to, create_params)
        replay = record["status"] in ACCEPTED_STATUSES
        ambiguous = record["status"] in DELIVERY_AMBIGUOUS_STATUSES
        if ambiguous and not record["target_session"]:
            raise RuntimeError(f"Codex thread creation is ambiguous; inspect the original request in {path}")
        if replay and not wait_reply:
            return _delivery_result(record, alias, replay, None, wait_reply)

        if replay and record.get("payload_offloaded") and record.get("payload_file"):
            delivery_message, _ = build_offloaded_stub(message, Path(record["payload_file"]), summary=summary)
        elif replay:
            delivery_message = message
        else:
            delivery_message = _prepare_delivery_message(
                path,
                record,
                message,
                message_id,
                inline=inline,
                offload_threshold=offload_threshold,
                summary=summary,
            )

        daemon = discover_codex_daemon(socket_path)
        if not daemon.get("ok"):
            raise RuntimeError(f"Codex daemon unavailable: {daemon}")
        with CodexRPCClient(daemon["socketPath"]) as client:
            if ambiguous:
                evidence, _ = _refresh_delivery(client, path, record, delivery_message)
                if not evidence["observed"]:
                    _save(path, record, status="delivery_unknown")
                    raise RuntimeError(f"Codex delivery is ambiguous; inspect the original request in {path}")
                replay = True
            elif not replay:
                _deliver_new(client, path, record, delivery_message, mode, create_params)
            reply = None
            if wait_reply or not replay:
                reply = _verify_delivery(client, path, record, delivery_message, verify_seconds, wait_reply, reply_timeout)
        append_audit({
            "action": "start_and_send" if create_params is not None else "send",
            "sender": record["sender"],
            "target": f"codex:{record['target_session']}",
            "message_id": message_id,
            "intent": extract_header_intent(message),
            "turn_id": record.get("turn_id"),
            "status": record["status"],
            "body_sha256": record.get("body_sha256"),
            "payload_offloaded": bool(record.get("payload_offloaded")),
            "payload_file": record.get("payload_file"),
            "receipt": str(path),
        })
        return _delivery_result(record, alias, replay, reply, wait_reply)


def start_thread(
    message: str,
    message_id: str,
    sender: dict[str, str],
    cwd: str | None = None,
    title: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    verify_seconds: float = 60.0,
    wait_reply: bool = False,
    reply_timeout: float = 300.0,
    receipt_path: Path | None = None,
    socket_path: str | None = None,
    in_reply_to: str | None = None,
    inline: bool = False,
    offload_threshold: int | None = None,
    summary: str | None = None,
) -> dict:
    create_params = {"cwd": str(Path(cwd).resolve()) if cwd else None, "title": title, "model": model, "effort": effort}
    return _deliver(
        None, message, message_id, sender, mode="start", verify_seconds=verify_seconds, wait_reply=wait_reply,
        reply_timeout=reply_timeout, receipt_path=receipt_path, socket_path=socket_path, in_reply_to=in_reply_to,
        create_params=create_params, inline=inline, offload_threshold=offload_threshold, summary=summary,
    )


def send_to_thread(
    thread_id: str,
    message: str,
    message_id: str,
    sender: dict[str, str],
    mode: str = "auto",
    verify_seconds: float = 60.0,
    wait_reply: bool = False,
    reply_timeout: float = 300.0,
    receipt_path: Path | None = None,
    socket_path: str | None = None,
    in_reply_to: str | None = None,
    inline: bool = False,
    offload_threshold: int | None = None,
    summary: str | None = None,
) -> dict:
    if mode not in {"auto", "steer", "start"}:
        raise ValueError(f"Unsupported Codex delivery mode {mode!r}")
    return _deliver(
        validate_session_id(thread_id), message, message_id, sender, mode=mode, verify_seconds=verify_seconds,
        wait_reply=wait_reply, reply_timeout=reply_timeout, receipt_path=receipt_path, socket_path=socket_path,
        in_reply_to=in_reply_to, inline=inline, offload_threshold=offload_threshold, summary=summary,
    )
