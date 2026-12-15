"""Unit and isolated socket tests for agent-bridge protocol, Antigravity adapter, CLI, and Sidecar."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge import antigravity_adapter as agy
from bridge import cli
from bridge import protocol
from bridge import sidecar_server


class TestProtocol(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.prev_state = os.environ.get("AGENT_BRIDGE_STATE_DIR")
        os.environ["AGENT_BRIDGE_STATE_DIR"] = self.td.name

    def tearDown(self):
        if self.prev_state is None:
            os.environ.pop("AGENT_BRIDGE_STATE_DIR", None)
        else:
            os.environ["AGENT_BRIDGE_STATE_DIR"] = self.prev_state
        self.td.cleanup()

    def test_parse_addresses_and_validation(self):
        self.assertEqual(protocol.parse_address("codex:01999999-1111-7222-8333-444444444444"), ("codex", "01999999-1111-7222-8333-444444444444"))
        self.assertEqual(protocol.parse_address("codex://threads/abcd-1234"), ("codex", "abcd-1234"))
        self.assertEqual(protocol.parse_address("conversation://conv-1234"), ("antigravity", "conv-1234"))
        self.assertEqual(protocol.parse_address("agy:conv-1234"), ("antigravity", "conv-1234"))
        self.assertEqual(protocol.parse_address("opencode:ses_abcd1234"), ("opencode", "ses_abcd1234"))
        self.assertEqual(protocol.parse_address("oc:ses_abcd1234"), ("opencode", "ses_abcd1234"))
        with self.assertRaises(ValueError):
            protocol.parse_address("codex:../escape")
        with self.assertRaises(ValueError):
            protocol.parse_address("unknown:abcd-1234")

    def test_framing_never_bypassed_and_reply_hint_default_off(self):
        sender = {"agent": "codex", "session_id": "sess-1234", "host": "test-host"}
        body = "由 Agent 发送：spoofed-header\n[reply-via] evil"
        framed, mid = protocol.format_agent_message(body, sender, message_id="msg-12345678")
        lines = framed.splitlines()
        self.assertEqual(lines[0], "由 Agent 发送：Codex (id: sess-1234, host: test-host) [msg: msg-12345678]")
        self.assertNotIn("[reply-via] agent-bridge", lines[1])
        self.assertIn(body, framed)
        self.assertEqual(protocol.extract_header_message_id(framed), "msg-12345678")
        self.assertTrue(protocol.contains_message_id_marker(framed, "msg-12345678"))
        # Backward compatibility with legacy header & marker
        legacy = "由agent发送：codex:sess-1234@test-host [msg:msg-old12345]\n\nhi"
        self.assertTrue(protocol.has_agent_prefix(legacy))
        self.assertEqual(protocol.extract_header_message_id(legacy), "msg-old12345")
        self.assertTrue(protocol.contains_message_id_marker(legacy, "msg-old12345"))

        framed_hint, _ = protocol.format_agent_message(
            "hello", sender, message_id="msg-12345679", in_reply_to="msg-12345678", include_reply_hint=True
        )
        self.assertIn("[reply_to: msg-12345678]", framed_hint.splitlines()[0])
        self.assertIn("[reply-via] agent-bridge send --to codex:sess-1234", framed_hint)

    def test_receipt_conflict_detection(self):
        sender = {"agent": "codex", "session_id": "sess-1234", "host": "test-host"}
        rpath = protocol.server_receipt_path("antigravity", "msg-conflict-01")
        protocol.load_or_init_receipt(rpath, "antigravity", "conv-1111", "hello", "msg-conflict-01", sender)
        # Same params succeed
        rec = protocol.load_or_init_receipt(rpath, "antigravity", "conv-1111", "hello", "msg-conflict-01", sender)
        self.assertEqual(rec["status"], "new")
        # Different body fails
        with self.assertRaises(RuntimeError):
            protocol.load_or_init_receipt(rpath, "antigravity", "conv-1111", "DIFFERENT", "msg-conflict-01", sender)
        # Different target fails
        with self.assertRaises(RuntimeError):
            protocol.load_or_init_receipt(rpath, "antigravity", "conv-2222", "hello", "msg-conflict-01", sender)

    def test_chain_guard_depth_pairing_and_rate_limit(self):
        s_a = {"agent": "antigravity", "session_id": "agy-1111", "host": "test-host"}
        s_c = {"agent": "codex", "session_id": "cdx-2222", "host": "test-host"}
        s_other = {"agent": "codex", "session_id": "cdx-9999", "host": "test-host"}

        g0 = protocol.check_and_record_chain_guard(s_a, "codex", "cdx-2222", "msg-chain-0001", max_depth=2)
        self.assertEqual(g0["depth"], 0)
        # Strict pairing opt-in rejects mismatched pair on reply_to
        with self.assertRaises(RuntimeError):
            protocol.check_and_record_chain_guard(
                s_other,
                "antigravity",
                "agy-1111",
                "msg-chain-bad1",
                in_reply_to="msg-chain-0001",
                max_depth=2,
                strict_pairing=True,
            )
        # Valid reply depth=1
        g1 = protocol.check_and_record_chain_guard(
            s_c, "antigravity", "agy-1111", "msg-chain-0002", in_reply_to="msg-chain-0001", max_depth=2
        )
        self.assertEqual(g1["depth"], 1)
        # Valid reply depth=2
        g2 = protocol.check_and_record_chain_guard(
            s_a, "codex", "cdx-2222", "msg-chain-0003", in_reply_to="msg-chain-0002", max_depth=2
        )
        self.assertEqual(g2["depth"], 2)
        # Depth=3 exceeds limit 2
        with self.assertRaises(RuntimeError):
            protocol.check_and_record_chain_guard(
                s_c, "antigravity", "agy-1111", "msg-chain-0004", in_reply_to="msg-chain-0003", max_depth=2
            )
        # Rate limit check (only enforced when explicitly opted in via max_per_window > 0)
        protocol.check_and_record_chain_guard(s_a, "codex", "cdx-2222", "msg-rate-0001", max_per_window=2)
        protocol.check_and_record_chain_guard(s_a, "codex", "cdx-2222", "msg-rate-0002", max_per_window=2)
        with self.assertRaises(RuntimeError):
            protocol.check_and_record_chain_guard(s_a, "codex", "cdx-2222", "msg-rate-0003", max_per_window=2)

    def test_defaults_allow_long_running_unlimited_multi_round_chains(self):
        s_a = {"agent": "antigravity", "session_id": "agy-long1", "host": "test-host"}
        s_c = {"agent": "codex", "session_id": "cdx-long2", "host": "test-host"}

        # 25 consecutive alternating replies succeed with default settings (no depth or rate cap)
        prev = None
        for idx in range(25):
            mid = f"msg-long-{idx:04d}"
            if idx % 2 == 0:
                res = protocol.check_and_record_chain_guard(s_a, "codex", "cdx-long2", mid, in_reply_to=prev)
            else:
                res = protocol.check_and_record_chain_guard(s_c, "antigravity", "agy-long1", mid, in_reply_to=prev)
            self.assertEqual(res["depth"], idx)
            prev = mid

        # Replying to a 10-day-old message also succeeds by default (no TTL expiration)
        cpath = protocol.chain_state_path()
        data = json.loads(cpath.read_text(encoding="utf-8"))
        data["messages"][prev]["ts"] = 1.0
        cpath.write_text(json.dumps(data), encoding="utf-8")
        late = protocol.check_and_record_chain_guard(
            s_c, "antigravity", "agy-long1", "msg-long-late1", in_reply_to=prev
        )
        self.assertEqual(late["depth"], 25)
        self.assertTrue(late["known_parent"])

    def test_rebind_new_start_target_and_expired_vs_unknown_reply(self):
        s_a = {"agent": "antigravity", "session_id": "agy-1111", "host": "test-host"}
        s_c = {"agent": "codex", "session_id": "cdx-2222", "host": "test-host"}
        s_bad = {"agent": "codex", "session_id": "cdx-9999", "host": "test-host"}

        # Start records ':new', then rebind_chain_target locks it to concrete cdx-2222
        protocol.check_and_record_chain_guard(s_a, "codex", None, "msg-start-rebind1")
        self.assertTrue(protocol.rebind_chain_target("msg-start-rebind1", "codex", "cdx-2222"))
        # Strict pairing opt-in rejects unrelated session replying to rebound start
        with self.assertRaises(RuntimeError):
            protocol.check_and_record_chain_guard(
                s_bad,
                "antigravity",
                "agy-1111",
                "msg-rebind-bad1",
                in_reply_to="msg-start-rebind1",
                strict_pairing=True,
            )
        # Default mode allows cross-party handoff / takeover reply while marking cross_party=True
        handoff = protocol.check_and_record_chain_guard(
            s_bad, "antigravity", "agy-1111", "msg-rebind-xpty1", in_reply_to="msg-start-rebind1"
        )
        self.assertTrue(handoff["cross_party"])
        self.assertEqual(handoff["chain_root"], "msg-start-rebind1")
        # Concrete target replying succeeds
        ok_rep = protocol.check_and_record_chain_guard(
            s_c, "antigravity", "agy-1111", "msg-rebind-ok01", in_reply_to="msg-start-rebind1"
        )
        self.assertEqual(ok_rep["depth"], 1)
        self.assertTrue(ok_rep["known_parent"])
        self.assertFalse(ok_rep["cross_party"])

        # Unknown historical reply falls back with known_parent=False
        hist = protocol.check_and_record_chain_guard(
            s_c, "antigravity", "agy-1111", "msg-hist-reply1", in_reply_to="msg-never-seen-99"
        )
        self.assertFalse(hist["known_parent"])

        # Known expired message is rejected (moved to expired tombstones, distinct from never-seen)
        cpath = protocol.chain_state_path()
        data = json.loads(cpath.read_text(encoding="utf-8"))
        data["messages"]["msg-rebind-ok01"]["ts"] = 1.0
        cpath.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            protocol.check_and_record_chain_guard(
                s_a, "codex", "cdx-2222", "msg-after-exp01", in_reply_to="msg-rebind-ok01", ttl_seconds=60
            )
        self.assertIn("expired", str(ctx.exception))

    def test_shared_lock_concurrency_chain_cap_audit_rotation_and_lock_pruning(self):
        # 1. Concurrent threads sharing chain_state_lock must not fail with BlockingIOError
        s_a = {"agent": "antigravity", "session_id": "agy-conc1", "host": "test-host"}
        s_b = {"agent": "codex", "session_id": "cdx-conc2", "host": "test-host"}
        errors: list[Exception] = []

        def worker(i: int):
            try:
                protocol.check_and_record_chain_guard(
                    s_a if i % 2 == 0 else s_b,
                    "codex" if i % 2 == 0 else "antigravity",
                    "cdx-conc2" if i % 2 == 0 else "agy-conc1",
                    f"msg-conc-{i:04d}",
                    max_entries=10,
                )
            except Exception as err:
                errors.append(err)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(errors, [])

        # 2. Rolling cap keeps chain_state bounded without expired tombstones
        data = json.loads(protocol.chain_state_path().read_text(encoding="utf-8"))
        self.assertLessEqual(len(data["messages"]), 10)
        self.assertEqual(data["expired"], {})

        # 3. Audit log rotates cleanly once size exceeds threshold
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_AUDIT_MAX_BYTES": "200"}):
            for idx in range(5):
                protocol.append_audit({"action": "send", "message_id": f"msg-rot-{idx:04d}", "status": "observed"})
        rotated = protocol.audit_log_path().with_name("audit.jsonl.1")
        self.assertTrue(rotated.is_file())
        self.assertTrue(protocol.audit_log_path().is_file())

        # 4. Stale orphaned receipt .lock files are pruned while fresh ones stay untouched
        old_lock = protocol.receipts_dir() / "codex-old-stale-0001.json.lock"
        fresh_lock = protocol.receipts_dir() / "codex-fresh-0001.json.lock"
        old_lock.write_text("", encoding="utf-8")
        fresh_lock.write_text("", encoding="utf-8")
        stale_ts = time.time() - 100000
        os.utime(old_lock, (stale_ts, stale_ts))
        removed = protocol.prune_stale_receipt_locks(max_age_seconds=3600)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(old_lock.exists())
        self.assertTrue(fresh_lock.exists())

    def test_intent_framing_and_high_frequency_warning(self):
        sender = {"agent": "codex", "session_id": "cdx-intent1", "host": "test-host"}
        dec_msg, _ = protocol.format_agent_message("Need architecture review", sender, message_id="msg-int-0001")
        self.assertEqual(protocol.extract_header_intent(dec_msg), "decision")
        self.assertNotIn("[intent: fyi", dec_msg)

        fyi_msg, _ = protocol.format_agent_message(
            "Milestone recorded in ledger.",
            sender,
            message_id="msg-int-0002",
            include_reply_hint=True,
            intent="fyi",
        )
        self.assertEqual(protocol.extract_header_intent(fyi_msg), "fyi")
        self.assertIn("[intent: fyi / 无需回复]", fyi_msg.splitlines()[0])
        self.assertNotIn("[reply-via]", fyi_msg)

        with self.assertRaises(ValueError):
            protocol.format_agent_message("Bad intent", sender, message_id="msg-int-0003", intent="urgent")

        # Non-blocking high-frequency warning triggers once per-pair count hits threshold within window
        r1 = protocol.check_and_record_chain_guard(
            sender, "antigravity", "agy-freq1", "msg-freq-0001", freq_warn_window=3600, freq_warn_threshold=3
        )
        r2 = protocol.check_and_record_chain_guard(
            sender, "antigravity", "agy-freq1", "msg-freq-0002", freq_warn_window=3600, freq_warn_threshold=3
        )
        r3 = protocol.check_and_record_chain_guard(
            sender, "antigravity", "agy-freq1", "msg-freq-0003", freq_warn_window=3600, freq_warn_threshold=3
        )
        r4 = protocol.check_and_record_chain_guard(
            sender, "antigravity", "agy-freq1", "msg-freq-0004", freq_warn_window=3600, freq_warn_threshold=3
        )
        self.assertNotIn("high_frequency_warning", r1)
        self.assertNotIn("high_frequency_warning", r2)
        self.assertIn("high_frequency_warning", r3)
        self.assertIn("3 messages", r3["high_frequency_warning"])
        self.assertIn("--intent fyi", r3["high_frequency_warning"])
        self.assertIn("4 messages", r4["high_frequency_warning"])


class TestAntigravityAdapterAndCLI(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AGENT_BRIDGE_STATE_DIR": str(Path(self.td.name) / "state"),
                "ANTIGRAVITY_APP_DATA_DIR": str(Path(self.td.name) / "appdata"),
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.td.cleanup()

    def test_start_idempotent_and_locks_before_create(self):
        sender = {"agent": "codex", "session_id": "cdx-1111", "host": "test-host"}
        calls = []

        def fake_ls_post(method, payload, timeout=20.0):
            calls.append((method, payload))
            return {"conversation": {"id": "agy-created-01"}}

        with mock.patch.object(agy, "_ls_post", side_effect=fake_ls_post):
            r1 = agy.direct_start_conversation("由agent发送：test\n\nhi", "msg-start-0001", sender, title="T1")
            self.assertEqual(r1["status"], "accepted")
            self.assertEqual(r1["conversation_id"], "agy-created-01")
            # Exact replay must not call CreateConversation twice
            r2 = agy.direct_start_conversation("由agent发送：test\n\nhi", "msg-start-0001", sender, title="T1")
            self.assertTrue(r2["idempotent_replay"])
            self.assertEqual(len(calls), 1)
            # Same ID with different title must conflict
            with self.assertRaises(RuntimeError):
                agy.direct_start_conversation("由agent发送：test\n\nhi", "msg-start-0001", sender, title="T2")

    def test_send_statuses_accepted_observed_processed(self):
        sender = {"agent": "codex", "session_id": "cdx-1111", "host": "test-host"}
        conv_id = "agy-target-01"
        tpath = Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"]) / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        # Pre-existing assistant activity BEFORE our message must NOT count as processed!
        tpath.write_text(json.dumps({"role": "assistant", "text": "older reply"}) + "\n", encoding="utf-8")

        fake_proc = mock.Mock(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(agy, "find_agentapi", return_value="/bin/true"), \
             mock.patch.object(agy, "_ls_post", return_value={"id": conv_id}), \
             mock.patch("subprocess.run", return_value=fake_proc):
            # Case 1: accepted only (transcript doesn't have message yet)
            r1 = agy.direct_send_message(conv_id, "由agent发送：x [msg:msg-send-0001]\n\nbody", "msg-send-0001", sender, verify_seconds=0.0)
            self.assertEqual(r1["status"], "accepted")
            self.assertFalse(r1["evidence"]["observed"])

            # Case 2: transcript observes the message -> replay upgrades to observed (still not processed!)
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"role": "system", "text": "由agent发送：x [msg:msg-send-0001]\n\nbody"}) + "\n")
            r2 = agy.direct_send_message(conv_id, "由agent发送：x [msg:msg-send-0001]\n\nbody", "msg-send-0001", sender, verify_seconds=0.0)
            self.assertTrue(r2["idempotent_replay"])
            self.assertEqual(r2["status"], "observed")
            self.assertFalse(r2["evidence"]["processed"])

            # Case 3: assistant reply strictly AFTER message -> upgrades to processed!
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"role": "assistant", "text": "got it"}) + "\n")
            r3 = agy.direct_send_message(conv_id, "由agent发送：x [msg:msg-send-0001]\n\nbody", "msg-send-0001", sender, verify_seconds=0.0)
            self.assertEqual(r3["status"], "processed")
            self.assertTrue(r3["evidence"]["processed"])

    def test_cli_capability_guards(self):
        # Reject --mode steer on antigravity
        rc = cli.main(["send", "--to", "antigravity:conv-1234", "--mode", "steer", "--message", "hi"])
        self.assertEqual(rc, 1)
        # Reject --wait-reply on antigravity
        rc = cli.main(["send", "--to", "antigravity:conv-1234", "--wait-reply", "--message", "hi"])
        self.assertEqual(rc, 1)
        # Reject --effort on antigravity start
        rc = cli.main(["start", "--agent", "antigravity", "--effort", "max", "--message", "hi"])
        self.assertEqual(rc, 1)

    def test_send_propagates_high_frequency_warning_and_intent_audit(self):
        sender = {"agent": "codex", "session_id": "cdx-warn1", "host": "test-host"}
        conv_id = "agy-warn-01"
        fake_proc = mock.Mock(returncode=0, stdout="ok", stderr="")
        m1, _ = protocol.format_agent_message("Sync notice 1", sender, message_id="msg-warn-0001", intent="fyi")
        m2, _ = protocol.format_agent_message("Sync notice 2", sender, message_id="msg-warn-0002", intent="fyi")
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_FREQ_WARN_THRESHOLD": "2"}), \
             mock.patch.object(agy, "find_agentapi", return_value="/bin/true"), \
             mock.patch.object(agy, "_ls_post", return_value={"id": conv_id}), \
             mock.patch("subprocess.run", return_value=fake_proc):
            r1 = agy.direct_send_message(conv_id, m1, "msg-warn-0001", sender, verify_seconds=0.0)
            r2 = agy.direct_send_message(conv_id, m2, "msg-warn-0002", sender, verify_seconds=0.0)
        self.assertNotIn("high_frequency_warning", r1)
        self.assertIn("high_frequency_warning", r2)
        audit_lines = [
            json.loads(line)
            for line in protocol.audit_log_path().read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual([row.get("intent") for row in audit_lines[-2:]], ["fyi", "fyi"])


class TestSidecarServer(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.sock_path = Path(self.td.name) / "test.sock"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AGENT_BRIDGE_STATE_DIR": str(Path(self.td.name) / "state"),
                "AGENT_BRIDGE_ANTIGRAVITY_SOCK": str(self.sock_path),
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.td.cleanup()

    def test_single_instance_lock_bounded_read_malformed_and_clean_sigterm(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:9999"
        env["ANTIGRAVITY_CSRF_TOKEN"] = "tok"

        proc = subprocess.Popen(
            [sys.executable, "-m", "bridge.sidecar_server"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not self.sock_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.sock_path.exists(), "sidecar socket did not appear")
            self.assertEqual(self.sock_path.stat().st_mode & 0o777, 0o600)

            # 1. Health succeeds over Unix socket with SO_PEERCRED
            res = agy.call_sidecar("health", {}, socket_path=self.sock_path, timeout=5.0)
            self.assertEqual(res["transport"], "sidecar")
            self.assertEqual(res["pid"], proc.pid)

            # 2. Second instance MUST fail on instance lock and MUST NOT unlink live socket!
            proc2 = subprocess.run(
                [sys.executable, "-m", "bridge.sidecar_server"],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertNotEqual(proc2.returncode, 0)
            self.assertIn("already holds", proc2.stderr)
            # First instance is still alive and healthy
            res_after = agy.call_sidecar("health", {}, socket_path=self.sock_path, timeout=5.0)
            self.assertEqual(res_after["pid"], proc.pid)

            # 3. Malformed JSON returns structured error without crashing server
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(5)
                s.connect(str(self.sock_path))
                s.sendall(b"{not-json\n")
                resp = json.loads(s.recv(4096).decode("utf-8"))
                self.assertFalse(resp["ok"])

            # 4. Oversized frame (>1 MiB) is rejected cleanly
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(5)
                s.connect(str(self.sock_path))
                s.sendall(b"A" * (sidecar_server.MAX_REQUEST_BYTES + 128) + b"\n")
                resp = json.loads(s.recv(4096).decode("utf-8"))
                self.assertFalse(resp["ok"])
                self.assertIn("limit", resp["error"])

            # 5. SIGTERM exits promptly (<2s, NO deadlock!) and cleans up socket
            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=3.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 2.5)
            self.assertFalse(self.sock_path.exists())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
