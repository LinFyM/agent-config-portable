"""Deliver an authorized event to an existing Codex thread, including when unloaded.

Use the existing daemon's Unix WebSocket control socket. Resume without settings
overrides, Steer an active turn, or start an idle thread directly and observe real
model activity. Only previously accepted Queue entries use Queue recovery.
"""
from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import socket
import subprocess
import time
import uuid


def utc():
    return datetime.now(timezone.utc).isoformat()


def save(path, record):
    partial = path.with_suffix(path.suffix + ".partial")
    partial.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


class RPCError(RuntimeError):
    def __init__(self, method, error):
        super().__init__(f"{method}: {error}")
        self.method, self.error = method, error


class Client:
    """One subscription to the existing daemon; never start or replace a server."""

    def __init__(self, socket_path):
        import websocket

        transport = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        transport.settimeout(10)
        try:
            transport.connect(str(socket_path))
            self.ws = websocket.create_connection("ws://localhost", socket=transport,
                                                  suppress_origin=True, timeout=10)
        except BaseException:
            transport.close()
            raise
        self.sequence, self.notifications = 0, deque()
        try:
            self.rpc("initialize", {"clientInfo": {"name": "codex_session_notify", "version": "1.0"},
                                    "capabilities": {"experimentalApi": True}})
            self.ws.send(json.dumps({"method": "initialized", "params": {}}))
        except BaseException:
            self.ws.close()
            raise

    def receive(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Codex response deadline exceeded; inspect receipt before resending")
        self.ws.settimeout(remaining)
        import websocket

        try:
            return json.loads(self.ws.recv())
        except websocket.WebSocketTimeoutException as error:
            raise TimeoutError("Codex response deadline exceeded") from error

    def rpc(self, method, params):
        self.sequence += 1
        request_id = self.sequence
        self.ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
        deadline = time.monotonic() + 30
        while True:
            response = self.receive(deadline)
            if response.get("id") == request_id:
                if "error" in response:
                    raise RPCError(method, response["error"])
                return response["result"]
            self.notifications.append(response)

    def event(self, deadline):
        return self.notifications.popleft() if self.notifications else self.receive(deadline)

    def close(self):
        self.ws.close()


def matches(item, record):
    if item.get("type") != "userMessage":
        return False
    return item.get("clientId") == record["client_message_id"] or any(
        value.get("type") == "text" and value.get("text") == record["message"]
        for value in item.get("content", []))


def actual_activity(item):
    kind = item.get("type")
    return ((kind == "agentMessage" and bool(item.get("text"))) or
            (kind == "reasoning" and bool(item.get("summary") or item.get("content"))) or
            kind in {"commandExecution", "mcpToolCall", "fileChange"})


def latest(client, thread):
    return client.rpc("thread/turns/list", {"threadId": thread, "limit": 1,
                                          "itemsView": "summary"})["data"]


def route(client, record, path):
    """Only explicit rejection permits changing routes; transport ambiguity does not."""
    thread, message = record["thread_id"], record["message"]
    for _ in range(2):
        turns = latest(client, thread)
        if turns and turns[0]["status"] == "inProgress":
            record.update(status="sending", route="steer", expected_turn_id=turns[0]["id"])
            save(path, record)
            try:
                response = client.rpc("turn/steer", {"threadId": thread,
                    "expectedTurnId": turns[0]["id"], "input": [{"type": "text", "text": message}]})
            except RPCError as error:
                if error.error.get("code") != -32600:
                    raise
                record.update(status="new", explicit_rejection=str(error))
                save(path, record)
                continue
            record.update(status="steered", turn_id=response["turnId"], accepted_utc=utc(),
                          processing_verified=False)
            save(path, record)
            return
        record.update(status="sending", route="start")
        save(path, record)
        try:
            turn = client.rpc("turn/start", {"threadId": thread,
                "clientUserMessageId": record["client_message_id"],
                "input": [{"type": "text", "text": message}]})["turn"]
        except RPCError as error:
            if error.error.get("code") != -32600:
                raise
            record.update(status="new", explicit_rejection=str(error))
            save(path, record)
            continue
        record.update(status="started", turn_id=turn["id"], accepted_utc=utc(),
                      processing_verified=False)
        save(path, record)
        return
    raise RuntimeError("Target turn changed twice; no message accepted")


def start_pending(client, record):
    """Start only our still-pending submission; an automatic-drain race is harmless."""
    thread = record["thread_id"]
    pending = client.rpc("thread/queue/list", {"threadId": thread})["data"]
    if not any(row["id"] == record["message_id"] for row in pending):
        return
    turns = latest(client, thread)
    if turns and turns[0]["status"] == "inProgress":
        return
    try:
        turn = client.rpc("thread/queue/start", {"threadId": thread,
                                                "queuedSubmissionId": record["message_id"]})["turn"]
        record["turn_id"] = turn["id"]
    except RPCError as error:
        if error.error.get("code") != -32600:
            raise
        record["start_race"] = str(error)


def verify(client, record, path, seconds):
    deadline = time.monotonic() + seconds
    try:
        while True:
            event = client.event(deadline)
            params = event.get("params", {})
            if params.get("threadId") != record["thread_id"]:
                continue
            item, turn = params.get("item", {}), params.get("turn", {})
            if matches(item, record) or any(matches(i, record) for i in turn.get("items", [])):
                record["turn_id"] = params.get("turnId", turn.get("id"))
            turn_id = params.get("turnId", turn.get("id"))
            if not record.get("turn_id") or turn_id != record["turn_id"]:
                continue
            method = event.get("method", "")
            if (actual_activity(item) or any(actual_activity(i) for i in turn.get("items", [])) or
                    (method.endswith("/delta") and bool(params.get("delta")))):
                record.update(status="processing_verified", processing_verified=True,
                              verified_utc=utc(), activity_method=method)
                save(path, record)
                return
            if method == "turn/completed" and turn.get("status") == "failed":
                raise RuntimeError(f"Target generation failed: {turn.get('error')}")
    except (TimeoutError, OSError):
        # One bounded history check handles a missing notification; do not send again.
        turns = client.rpc("thread/turns/list", {"threadId": record["thread_id"], "limit": 3,
                                               "itemsView": "full"})["data"]
        for turn in turns:
            if any(matches(i, record) for i in turn["items"]) and any(
                    actual_activity(i) for i in turn["items"]):
                record.update(status="processing_verified", processing_verified=True,
                              turn_id=turn["id"], verified_utc=utc(), activity_method="persisted_items")
                save(path, record)
                return
        raise TimeoutError("Message accepted, but actual model activity was not verified; do not resend")


def deliver(client, record, path, seconds):
    resumed = client.rpc("thread/resume", {"threadId": record["thread_id"], "excludeTurns": True})
    record["resumed_settings"] = {key: resumed.get(key) for key in (
        "model", "modelProvider", "reasoningEffort", "cwd", "approvalPolicy", "serviceTier")}
    record["settings_overrides"] = []
    save(path, record)
    if record["status"] not in {"queued", "started"}:
        route(client, record, path)
    if record["status"] == "queued":
        start_pending(client, record)
        save(path, record)
        verify(client, record, path, seconds)
    elif record["status"] == "started":
        verify(client, record, path, seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--message-file", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--wait-channel")
    parser.add_argument("--exit-file", type=Path)
    parser.add_argument("--verify-seconds", type=float, default=60)
    args = parser.parse_args()
    message = args.message_file.read_text(encoding="utf-8")
    if not message.startswith("由agent发送：") or not message.splitlines()[0][len("由agent发送："):].strip():
        parser.error("Message must identify its agent/session sender on the first line")
    if bool(args.wait_channel) != bool(args.exit_file):
        parser.error("An event wait requires both --wait-channel and --exit-file")
    args.receipt.parent.mkdir(parents=True, exist_ok=True)
    with args.receipt.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = json.loads(args.receipt.read_text()) if args.receipt.exists() else {
            "schema_version": "codex_session_delivery_v1", "created_utc": utc(),
            "thread_id": args.thread, "message": message, "client_message_id": str(uuid.uuid4()),
            "status": "waiting" if args.wait_channel else "new"}
        if record["thread_id"] != args.thread or record["message"] != message:
            raise RuntimeError("Receipt belongs to a different message; nothing sent")
        if record["status"] in {"steered", "processing_verified"}:
            return
        if record["status"] in {"sending", "delivery_unknown"}:
            raise RuntimeError("Previous delivery is ambiguous; inspect target before another mutation")
        record.update(wait_channel=args.wait_channel, exit_file=str(args.exit_file) if args.exit_file else None)
        save(args.receipt, record)
        if args.wait_channel and not args.exit_file.exists():
            subprocess.run(["tmux", "wait-for", args.wait_channel], check=True)
        if args.exit_file:
            record["batch_exit_code"] = int(args.exit_file.read_text().strip())
        client = None
        try:
            client = Client(args.socket)
            deliver(client, record, args.receipt, args.verify_seconds)
        except BaseException as error:
            record.update(error=str(error), error_utc=utc())
            if record["status"] == "sending":
                record["status"] = "delivery_unknown"
            save(args.receipt, record)
            raise
        finally:
            if client is not None:
                client.close()
        print(json.dumps({key: record.get(key) for key in (
            "status", "thread_id", "message_id", "turn_id", "processing_verified")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
