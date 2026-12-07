"""Unit tests for clean untruncated paginated inspect across Antigravity/Codex/OpenCode and OpenCode adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge import antigravity_adapter as agy
from bridge import board
from bridge import opencode_adapter as opencode
from bridge import protocol
from bridge import roster


def _init_fake_opencode_db(db_path: Path, repo_dir: Path, wt_dir: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            slug TEXT,
            directory TEXT,
            title TEXT,
            agent TEXT,
            model TEXT,
            time_created INTEGER,
            time_updated INTEGER,
            time_busy INTEGER,
            time_idle INTEGER,
            time_archived INTEGER
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT,
            type TEXT,
            seq INTEGER,
            time_created INTEGER,
            time_updated INTEGER,
            data TEXT
        );
        CREATE TABLE session_part (
            message_id TEXT,
            session_id TEXT,
            ordinal INTEGER,
            type TEXT,
            call_id TEXT,
            time_created INTEGER,
            time_updated INTEGER,
            data TEXT
        );
        """
    )
    model_json = json.dumps({"id": "gpt-6.2-sol", "providerID": "openai", "variant": "xhigh"})
    conn.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses_active01", "p1", "clean-fox", str(repo_dir), "Workbench Owner", "build", model_json, 1000, 5000, 4900, 5000, None),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses_wt000002", "p1", "fast-owl", str(wt_dir), "Worktree Cleanup", "build", model_json, 1000, 4500, 4400, 4300, None),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses_archived", "p1", "old-cat", str(repo_dir), "Archived Old", "build", model_json, 1000, 2000, 1500, 2000, 2500),
    )
    # 6 complete turns in ses_active01 (including a >3000-char assistant reply + reasoning + tool parts)
    long_reply = "A" * 3500 + " END_MARKER"
    seq = 1
    for i in range(6):
        um = f"msg_u{i}"
        am = f"msg_a{i}"
        conn.execute(
            "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
            (um, "ses_active01", "user", seq, 1000 + i * 100, 1000 + i * 100, json.dumps({"text": f"User question {i}"})),
        )
        seq += 1
        conn.execute(
            "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
            (am, "ses_active01", "assistant", seq, 1050 + i * 100, 1050 + i * 100, json.dumps({"agent": "build"})),
        )
        conn.execute(
            "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
            (am, "ses_active01", 0, "reasoning", None, 1050, 1050, json.dumps({"type": "reasoning", "text": "INTERNAL_THINKING"})),
        )
        conn.execute(
            "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
            (am, "ses_active01", 1, "tool", "call_1", 1051, 1051, json.dumps({"type": "tool", "name": "bash"})),
        )
        reply_body = long_reply if i == 5 else f"Assistant answer {i}"
        conn.execute(
            "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
            (am, "ses_active01", 2, "text", None, 1052, 1052, json.dumps({"type": "text", "text": reply_body})),
        )
        seq += 1
    conn.commit()
    conn.close()


class TestCleanInspectAndOpenCode(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)
        self.wt = self.root / "repo-wt"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "wt", str(self.wt)], check=True)

        self.db_path = self.root / "opencode.db"
        _init_fake_opencode_db(self.db_path, self.repo, self.wt)
        self.appdata = self.root / "appdata"
        self.state = self.root / "state"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AGENT_BRIDGE_STATE_DIR": str(self.state),
                "AGENT_BRIDGE_OPENCODE_DB": str(self.db_path),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.appdata),
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-tok",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.td.cleanup()

    def test_antigravity_clean_untruncated_inspect_and_pagination(self):
        conv_id = "conv-clean-01"
        logs_dir = self.appdata / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        compact_lines = []
        full_lines = []
        long_answer = "LONG_ASSISTANT_BODY_" + ("X" * 4500) + "_TAIL"

        step = 0
        for turn in range(6):
            u_entry = {
                "step_index": step,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": f"2026-12-07T00:0{turn}:00Z",
                "content": f"<USER_REQUEST>\nQuestion {turn}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>",
            }
            compact_lines.append(json.dumps(u_entry, ensure_ascii=False))
            full_lines.append(json.dumps(u_entry, ensure_ascii=False))
            step += 1

            # Tool call step with NO visible content + raw GENERIC tool output (must be filtered by default)
            tc_entry = {
                "step_index": step,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "thinking": "SECRET_THINKING",
                "tool_calls": [{"name": "run_command", "args": {}}],
            }
            compact_lines.append(json.dumps(tc_entry))
            full_lines.append(json.dumps(tc_entry))
            step += 1

            gen_entry = {"step_index": step, "source": "MODEL", "type": "GENERIC", "content": "NOISY_TOOL_OUTPUT"}
            compact_lines.append(json.dumps(gen_entry))
            full_lines.append(json.dumps(gen_entry))
            step += 1

            # Final assistant answer; turn 5 is truncated in transcript.jsonl and full in transcript_full.jsonl
            if turn == 5:
                c_ans = {
                    "step_index": step,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": long_answer[:200] + "<truncated>",
                    "truncated_fields": ["content"],
                    "thinking": "SECRET_THINKING",
                }
                f_ans = {
                    "step_index": step,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": long_answer,
                    "thinking": "SECRET_THINKING",
                }
            else:
                c_ans = f_ans = {
                    "step_index": step,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": f"Answer {turn}",
                    "thinking": "SECRET_THINKING",
                }
            compact_lines.append(json.dumps(c_ans, ensure_ascii=False))
            full_lines.append(json.dumps(f_ans, ensure_ascii=False))
            step += 1

        # Also add a routine system task finish notification (filtered by default) and an agent message (kept!)
        sys_noise = {"step_index": step, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "Task id x finished"}
        compact_lines.append(json.dumps(sys_noise))
        full_lines.append(json.dumps(sys_noise))
        step += 1

        sys_agent = {
            "step_index": step,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "content": "<SYSTEM_MESSAGE>\n[Message] content=由 Agent 发送：Codex (id: cdx-1, host: test-host) [msg: msg-99999999]\n\nPeer ping\n</SYSTEM_MESSAGE>",
        }
        compact_lines.append(json.dumps(sys_agent, ensure_ascii=False))
        full_lines.append(json.dumps(sys_agent, ensure_ascii=False))

        (logs_dir / "transcript.jsonl").write_text("\n".join(compact_lines) + "\n", encoding="utf-8")
        (logs_dir / "transcript_full.jsonl").write_text("\n".join(full_lines) + "\n", encoding="utf-8")

        fake_conv = {"id": conv_id, "annotations": {"title": "Test"}, "metadata": {}, "state": {"runState": "RUN_STATE_IDLE"}}
        with mock.patch.object(agy, "_ls_post", return_value=fake_conv):
            # Default: latest 4 clean turns (from_latest 4..1, turn_index 3..6)
            res = agy.direct_inspect_conversation(conv_id, full=True)
            self.assertEqual(res["history"]["total_turns"], 7)
            self.assertEqual(res["history"]["returned_turns"], 4)
            self.assertEqual(res["history"]["from_latest_range"], [1, 4])
            self.assertEqual([t["from_latest"] for t in res["turns"]], [4, 3, 2, 1])
            self.assertTrue(res["history"]["has_older"])
            self.assertEqual(res["history"]["older_turns_count"], 3)
            self.assertIn("--range 5:7", res["history"]["read_older_command"])
            self.assertIn("--all", res["history"]["read_all_command"])

            dump = json.dumps(res["turns"], ensure_ascii=False)
            self.assertNotIn("NOISY_TOOL_OUTPUT", dump)
            self.assertNotIn("SECRET_THINKING", dump)
            self.assertNotIn("ADDITIONAL_METADATA", dump)
            self.assertNotIn("Task id x finished", dump)
            # Full untruncated 4500+ char answer restored from transcript_full.jsonl!
            self.assertIn(long_answer, dump)
            self.assertEqual(res["turns"][-1]["messages"][0]["role"], "agent_message")
            self.assertIn("Peer ping", res["turns"][-1]["messages"][0]["text"])

            # Direct reverse range 5..7 (and reversed 7..5) -> gets turns 0, 1, 2 cleanly!
            older = agy.direct_inspect_conversation(conv_id, last_from=5, last_to=7, full=True)
            self.assertEqual([t["turn_index"] for t in older["turns"]], [0, 1, 2])
            self.assertEqual([t["from_latest"] for t in older["turns"]], [7, 6, 5])
            self.assertFalse(older["history"]["has_older"])
            self.assertIsNone(older["history"]["read_older_command"])
            self.assertEqual(older["turns"][0]["messages"][0]["text"], "Question 0")

            # Reversed order (last_from=7, last_to=5) and single turn (last_from=6, last_to=6)
            rev = agy.direct_inspect_conversation(conv_id, last_from=7, last_to=5, full=True)
            self.assertEqual([t["turn_index"] for t in rev["turns"]], [0, 1, 2])
            single = agy.direct_inspect_conversation(conv_id, last_from=6, last_to=6, full=True)
            self.assertEqual([t["turn_index"] for t in single["turns"]], [1])
            self.assertEqual([t["from_latest"] for t in single["turns"]], [6])

        # Verify parse_reverse_range parser edge cases
        self.assertEqual(protocol.parse_reverse_range("5:12"), (5, 12))
        self.assertEqual(protocol.parse_reverse_range("12:5"), (5, 12))
        self.assertEqual(protocol.parse_reverse_range("5-12"), (5, 12))
        self.assertEqual(protocol.parse_reverse_range("7"), (7, 7))
        with self.assertRaises(ValueError):
            protocol.parse_reverse_range("0:4")
        with self.assertRaises(ValueError):
            protocol.parse_reverse_range("abc")

    def test_opencode_list_inspect_peers_roster_and_send(self):
        # 1. Health & List
        h = opencode.health()
        self.assertTrue(h["ok"])
        self.assertEqual(h["active_sessions"], 2)
        self.assertEqual(h["total_sessions"], 3)

        listed = opencode.list_sessions(limit=10, archived=False)
        self.assertEqual([s["id"] for s in listed["sessions"]], ["ses_active01", "ses_wt000002"])
        self.assertEqual(listed["sessions"][1]["status"], "active")
        self.assertEqual(listed["sessions"][0]["status"], "idle")

        # 2. Clean untruncated reverse-range inspect
        insp = opencode.inspect_session("ses_active01", full=True)
        self.assertEqual(insp["history"]["total_turns"], 6)
        self.assertEqual(insp["history"]["returned_turns"], 4)
        self.assertEqual(insp["history"]["from_latest_range"], [1, 4])
        self.assertTrue(insp["history"]["has_older"])
        self.assertEqual(insp["history"]["older_turns_count"], 2)
        self.assertIn("--range 5:6", insp["history"]["read_older_command"])
        last_reply = insp["turns"][-1]["messages"][-1]["text"]
        self.assertTrue(last_reply.endswith("END_MARKER"))
        self.assertGreater(len(last_reply), 3500)
        self.assertNotIn("INTERNAL_THINKING", json.dumps(insp["turns"]))

        # Older window via reverse range 5..6 (and clamping when 5..12 > 6)
        older = opencode.inspect_session("ses_active01", last_from=5, last_to=12, full=True)
        self.assertEqual([t["turn_index"] for t in older["turns"]], [0, 1])
        self.assertEqual([t["from_latest"] for t in older["turns"]], [6, 5])
        self.assertFalse(older["history"]["has_older"])

        # 3. Peers discovery across repo & sibling worktree
        oc_peers, oc_warn = board._query_opencode_peers(
            str(board.resolve_workspace_identity(self.repo)["repo_id"]),
            str(self.repo.resolve()),
            "",
            10,
        )
        self.assertEqual(oc_warn, [])
        self.assertEqual({p["address"] for p in oc_peers}, {"opencode:ses_active01", "opencode:ses_wt000002"})

        # 4. Roster archival auto-reconciliation prunes archived OpenCode session + zombie claim
        roster.register_roster(
            self.repo,
            {"agent": "opencode", "session_id": "ses_active01", "host": "h"},
            role="工作台维护",
            purpose="live",
            reconcile=False,
        )
        roster.register_roster(
            self.repo,
            {"agent": "opencode", "session_id": "ses_archived", "host": "h"},
            role="旧归档",
            purpose="archived",
            reconcile=False,
        )
        board.claim_workspace(
            self.repo, {"agent": "opencode", "session_id": "ses_archived", "host": "h"}, "stale", files=["README.md"], reconcile=False
        )
        pr = roster.prune_roster(self.repo)
        self.assertEqual([r["address"] for r in pr["pruned_roster"]], ["opencode:ses_archived"])
        self.assertEqual([c["address"] for c in pr["pruned_claims"]], ["opencode:ses_archived"])
        self.assertEqual(pr["remaining_roster_count"], 1)

        # 5. OpenCode send_message preserves model/variant/agent, enforces canonical header, writes receipt & verifies DB
        fake_oc = self.root / "fake-opencode.py"
        fake_oc.write_text(
            f"""#!/usr/bin/env python3
import json, sqlite3, sys
args = sys.argv[1:]
sid = args[args.index("--session") + 1]
model = args[args.index("--model") + 1]
msg = args[args.index("--") + 1]
assert model == "openai/gpt-6.2-sol#xhigh", f"bad model {{model}}"
assert msg.startswith("由 Agent 发送："), f"missing prefix {{msg}}"
conn = sqlite3.connect({str(self.db_path)!r})
conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", ("msg_u99", sid, "user", 99, 9000, 9000, json.dumps({{"text": msg}})))
conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", ("msg_a99", sid, "assistant", 100, 9100, 9100, json.dumps({{"agent": "build"}})))
conn.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)", ("msg_a99", sid, 0, "text", None, 9100, 9100, json.dumps({{"type": "text", "text": "ACK_FROM_OPENCODE"}})))
conn.commit()
conn.close()
""",
            encoding="utf-8",
        )
        fake_oc.chmod(fake_oc.stat().st_mode | stat.S_IXUSR)

        sender = {"agent": "antigravity", "session_id": "agy-1234", "host": "test-host"}
        formatted, mid = protocol.format_agent_message("Please verify UI", sender, message_id="msg-oc-test01")
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_OPENCODE_BIN": str(fake_oc)}):
            res = opencode.send_message("ses_active01", formatted, mid, sender, verify_seconds=5.0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "processed")
        self.assertTrue(res["evidence"]["observed"])
        self.assertTrue(res["evidence"]["processed"])
        self.assertIn("ACK_FROM_OPENCODE", res["evidence"]["reply_preview"])

        # Idempotent replay does NOT resend
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_OPENCODE_BIN": str(fake_oc)}):
            rep = opencode.send_message("ses_active01", formatted, mid, sender, verify_seconds=1.0)
        self.assertTrue(rep["idempotent_replay"])

    def test_consecutive_inputs_before_single_reply_merge_into_one_turn(self):
        # 1. Antigravity: 3 consecutive user inputs + 1 combined assistant reply -> 1 single turn
        conv_id = "conv-multi-in"
        logs_dir = self.appdata / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        lines = [
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nPart A\n</USER_REQUEST>"}),
            json.dumps({"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nPart B\n</USER_REQUEST>"}),
            json.dumps({"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nPart C\n</USER_REQUEST>"}),
            json.dumps({"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Combined reply for A+B+C"}),
            json.dumps({"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nNext question\n</USER_REQUEST>"}),
            json.dumps({"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Next answer"}),
        ]
        (logs_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        fake_conv = {"id": conv_id, "annotations": {"title": "Multi"}, "metadata": {}, "state": {"runState": "RUN_STATE_IDLE"}}
        with mock.patch.object(agy, "_ls_post", return_value=fake_conv):
            res = agy.direct_inspect_conversation(conv_id, full=True)
        self.assertEqual(res["history"]["total_turns"], 2)
        self.assertEqual([m["role"] for m in res["turns"][0]["messages"]], ["user", "user", "user", "assistant"])
        self.assertEqual([m["role"] for m in res["turns"][1]["messages"]], ["user", "assistant"])

        # 2. OpenCode: 2 consecutive user messages + 1 combined assistant reply -> 1 single turn
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ses_multi01", "p1", "multi", str(self.repo), "Multi In", "build", "{}", 1000, 2000, 1500, 2000, None),
        )
        conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", ("mu1", "ses_multi01", "user", 1, 1000, 1000, json.dumps({"text": "First burst"})))
        conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", ("mu2", "ses_multi01", "user", 2, 1001, 1001, json.dumps({"text": "Second burst"})))
        conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", ("ma1", "ses_multi01", "assistant", 3, 1002, 1002, json.dumps({"agent": "build"})))
        conn.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)", ("ma1", "ses_multi01", 0, "text", None, 1002, 1002, json.dumps({"type": "text", "text": "Combined OpenCode reply"})))
        conn.commit()
        conn.close()

        oc_res = opencode.inspect_session("ses_multi01", full=True)
        self.assertEqual(oc_res["history"]["total_turns"], 1)
        self.assertEqual([m["role"] for m in oc_res["turns"][0]["messages"]], ["user", "user", "assistant"])


if __name__ == "__main__":
    unittest.main()
