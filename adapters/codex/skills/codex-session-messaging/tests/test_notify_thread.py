"""Delivery regressions: accepted queue entries must start without the Desktop UI."""
from collections import deque
import importlib.util
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location("notify", Path(__file__).parents[1] / "scripts/notify_thread.py")
notify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(notify)


def record(status="new"):
    return {"thread_id": "target", "client_message_id": "client", "message": "authorized body",
            "status": status, "message_id": "queued"} if status == "queued" else {
            "thread_id": "target", "client_message_id": "client", "message": "authorized body", "status": status}


def user():
    return {"type": "userMessage", "clientId": "client", "content": [{"type": "text", "text": "authorized body"}]}


class FakeClient:
    def __init__(self, replies, events=()):
        self.replies, self.events, self.calls = deque(replies), deque(events), []

    def rpc(self, method, params):
        self.calls.append((method, params))
        expected, value = self.replies.popleft()
        assert method == expected
        if isinstance(value, Exception):
            raise value
        return value

    def event(self, deadline):
        if not self.events:
            raise TimeoutError("test deadline")
        return self.events.popleft()


def event(method, turn="turn", **params):
    return {"method": method, "params": {"threadId": "target", "turnId": turn, **params}}


def test_unloaded_target_resumes_without_overrides_and_starts_directly(tmp_path):
    client = FakeClient([
        ("thread/resume", {"model": "original", "reasoningEffort": "max"}),
        ("thread/turns/list", {"data": []}),
        ("turn/start", {"turn": {"id": "turn"}}),
    ], [event("item/agentMessage/delta", delta="actual model reply")])
    receipt = record()
    notify.deliver(client, receipt, tmp_path / "receipt.json", 1)
    assert client.calls[0] == ("thread/resume", {"threadId": "target", "excludeTurns": True})
    assert receipt["status"] == "processing_verified" and receipt["settings_overrides"] == []
    assert receipt["resumed_settings"]["model"] == "original"


def test_direct_start_never_uses_queue(tmp_path):
    client = FakeClient([
        ("thread/resume", {}), ("thread/turns/list", {"data": []}),
        ("turn/start", {"turn": {"id": "turn"}}),
    ], [event("item/started", item=user()),
        event("item/agentMessage/delta", turn="unrelated", delta="ignore"),
        event("item/agentMessage/delta", delta="reply")])
    receipt = record()
    notify.deliver(client, receipt, tmp_path / "receipt.json", 1)
    assert receipt["turn_id"] == "turn" and receipt["processing_verified"]
    assert not any(method.startswith("thread/queue/") for method, _ in client.calls)


def test_active_thread_uses_expected_turn_and_does_not_claim_consumption(tmp_path):
    client = FakeClient([
        ("thread/resume", {}),
        ("thread/turns/list", {"data": [{"id": "active", "status": "inProgress"}]}),
        ("turn/steer", {"turnId": "active"}),
    ])
    receipt = record()
    notify.deliver(client, receipt, tmp_path / "receipt.json", 1)
    assert receipt["status"] == "steered" and not receipt["processing_verified"]
    assert client.calls[-1][1]["expectedTurnId"] == "active"


def test_pending_accepted_message_is_resumed_without_duplicate_send(tmp_path):
    client = FakeClient([
        ("thread/resume", {}), ("thread/queue/list", {"data": []}),
    ], [event("item/started", item=user()), event("item/agentMessage/delta", delta="reply")])
    receipt = record("queued")
    notify.deliver(client, receipt, tmp_path / "receipt.json", 1)
    assert receipt["processing_verified"]
    assert not any(method == "thread/queue/add" for method, _ in client.calls)


def test_transport_timeout_does_not_fall_back_to_second_send(tmp_path):
    client = FakeClient([
        ("thread/resume", {}), ("thread/turns/list", {"data": []}),
        ("turn/start", TimeoutError("response unknown")),
    ])
    receipt = record()
    with pytest.raises(TimeoutError):
        notify.deliver(client, receipt, tmp_path / "receipt.json", 1)
    assert receipt["status"] == "sending" and not client.replies
    assert sum(method == "turn/start" for method, _ in client.calls) == 1


def test_acceptance_and_empty_reasoning_are_not_activity(tmp_path):
    client = FakeClient([("thread/turns/list", {"data": [{"id": "turn", "items": [user()]}]})],
        [event("item/started", item=user()), event("item/started", item={"type": "reasoning", "summary": []})])
    receipt = record("queued")
    with pytest.raises(TimeoutError, match="actual model activity"):
        notify.verify(client, receipt, tmp_path / "receipt.json", 1)
    assert receipt["status"] == "queued" and not receipt.get("processing_verified")


def test_explicit_idle_to_active_race_refreshes_and_steers(tmp_path):
    client = FakeClient([
        ("thread/resume", {}), ("thread/turns/list", {"data": []}),
        ("turn/start", notify.RPCError("turn/start", {"code": -32600, "message": "active turn"})),
        ("thread/turns/list", {"data": [{"id": "new-active", "status": "inProgress"}]}),
        ("turn/steer", {"turnId": "new-active"}),
    ])
    receipt = record()
    notify.deliver(client, receipt, tmp_path / "receipt.json", 1)
    assert receipt["status"] == "steered" and receipt["turn_id"] == "new-active"
