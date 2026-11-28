#!/usr/bin/env python3
"""Stdlib unittest suite for scripts/sim.py."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sim  # noqa: E402


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class SimUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = self.root / "sim-store"
        self.cfg_path = self.root / "config.json"
        self._old_cfg = os.environ.get("SIM_CONFIG")
        self._old_dir = os.environ.get("SIM_DIR")
        os.environ["SIM_CONFIG"] = str(self.cfg_path)
        os.environ["SIM_DIR"] = str(self.store)

    def tearDown(self) -> None:
        if self._old_cfg is None:
            os.environ.pop("SIM_CONFIG", None)
        else:
            os.environ["SIM_CONFIG"] = self._old_cfg
        if self._old_dir is None:
            os.environ.pop("SIM_DIR", None)
        else:
            os.environ["SIM_DIR"] = self._old_dir
        self.tmp.cleanup()

    def test_init_idempotent(self) -> None:
        res1 = sim.init_store()
        self.assertTrue(res1["created"])
        ledger_path = Path(res1["ledgerPath"])
        self.assertTrue(ledger_path.is_file())

        # Record something, then re-init must not overwrite
        sim.record_attempt(name="Silent CLI failure", what="Add exit check", target="wiki")
        res2 = sim.init_store()
        self.assertFalse(res2["created"])
        ledger = sim.load_ledger(ledger_path)
        self.assertEqual(len(ledger["problems"]), 1)

    def test_record_exact_match_supersedes_and_verify(self) -> None:
        r1 = sim.record_attempt(
            name="Unbounded tool output blows context",
            what="Add head+tail truncation to CLI wrapper",
            files=["scripts/wiki.py"],
            predicted=["Eliminate truncation retries on large files"],
            transfer_class="interface",
            target="wiki",
            harness="agy",
            model="gemini-4-neon-high",
            sessions_reviewed=["sess-1"],
        )
        self.assertTrue(r1["createdProblem"])
        self.assertEqual(r1["problemId"], "P1")
        self.assertEqual(r1["attemptId"], "P1-a1")

        # Verify as partial
        v1 = sim.verify_attempt(
            attempt_id="P1-a1",
            outcome="partial",
            fixed=["Small outputs clean"],
            missed=["Large stderr still untruncated"],
            evidence_sessions=["sess-2"],
            notes="Stderr bypassed wrapper",
        )
        self.assertEqual(v1["status"], "verified")
        self.assertEqual(v1["outcome"], "partial")

        # Exact-name match (case & whitespace insensitive) auto-appends and supersedes P1-a1
        r2 = sim.record_attempt(
            name="  unbounded tool output blows context ",
            what="Truncate stderr as well as stdout",
            files=["scripts/wiki.py"],
            predicted=["Eliminate stderr context bloat"],
            transfer_class="interface",
            target="wiki",
            harness="codex",
            model="gpt-5.6-sol",
            supersedes="P1-a1",
        )
        self.assertFalse(r2["createdProblem"])
        self.assertEqual(r2["matchedBy"], "exact-name")
        self.assertEqual(r2["problemId"], "P1")
        self.assertEqual(r2["attemptId"], "P1-a2")
        self.assertTrue(r2["supersededMarked"])

        ledger = sim.load_ledger(sim.resolve_ledger_path())
        attempts = ledger["problems"][0]["attempts"]
        self.assertEqual(len(attempts), 2)
        # Superseded attempt retains full observed history
        self.assertEqual(attempts[0]["status"], "superseded")
        self.assertEqual(attempts[0]["outcome"], "partial")
        self.assertEqual(attempts[0]["observed"]["missed"], ["Large stderr still untruncated"])
        self.assertEqual(attempts[1]["status"], "pending")

    def test_merge_and_alias_resolution(self) -> None:
        sim.record_attempt(name="Root cause A", what="Edit 1", target="wiki")
        sim.record_attempt(name="Root cause B", what="Edit 2", target="wiki")
        sim.record_attempt(name="Root cause C", what="Edit 3", target="wiki")

        m1 = sim.merge_problems("P2", "P1")
        self.assertEqual(m1["mergedInto"], "P1")
        self.assertEqual(m1["totalAttempts"], 2)
        self.assertEqual(m1["aliases"], {"P2": "P1"})

        # Transitive merge: P1 into P3 -> P2 should now point to P3 too
        m2 = sim.merge_problems("P1", "P3")
        self.assertEqual(m2["mergedInto"], "P3")
        self.assertEqual(m2["totalAttempts"], 3)
        self.assertEqual(m2["aliases"]["P1"], "P3")
        self.assertEqual(m2["aliases"]["P2"], "P3")

        # Recording against legacy alias P2 resolves to P3
        r4 = sim.record_attempt(problem_id="P2", what="Edit 4", target="wiki")
        self.assertEqual(r4["problemId"], "P3")
        self.assertEqual(r4["attemptId"], "P3-a4")

        prompt_md = sim.format_ledger_prompt(sim.load_ledger(sim.resolve_ledger_path()))
        self.assertIn("Aliases: P1->P3, P2->P3", prompt_md)
        self.assertIn("Edit 4", prompt_md)

    def test_audit_detects_pending_misses_and_model_drift(self) -> None:
        sim.record_attempt(
            name="Model verbosity loop",
            what="Add strict output cap prompt",
            transfer_class="model",
            target="wiki",
            harness="codex",
            model="gpt-5.6-sol",
        )
        sim.verify_attempt(
            attempt_id="P1-a1",
            outcome="missed",
            missed=["Still exceeded turns"],
            evidence_sessions=["s-10"],
        )
        sim.record_attempt(
            name="Missing python3 in sandbox",
            what="Document fallback path",
            transfer_class="interface",
            target="wiki",
            harness="agy",
            model="gemini-4-neon-high",
        )

        aud = sim.audit_ledger(current_model="gemini-4-neon-high", current_harness="agy")
        self.assertEqual(aud["counts"]["problems"], 2)
        self.assertEqual(aud["counts"]["attempts"], 2)
        self.assertEqual(len(aud["pendingAttempts"]), 1)
        self.assertEqual(aud["pendingAttempts"][0]["attemptId"], "P2-a1")
        self.assertEqual(len(aud["unresolvedMisses"]), 1)
        self.assertEqual(aud["unresolvedMisses"][0]["attemptId"], "P1-a1")
        self.assertEqual(len(aud["modelDriftedAttempts"]), 1)
        self.assertEqual(aud["modelDriftedAttempts"][0]["attemptId"], "P1-a1")

    def test_parsers_agy_codex_pi_claude_and_digest(self) -> None:
        logs = self.root / "logs"

        # 1. AGY transcript with tool failure, retry loop, and cancel
        agy_file = logs / "agy" / "conv-123" / ".system_generated" / "logs" / "transcript.jsonl"
        write_jsonl(
            agy_file,
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-28T21:00:00Z",
                    "content": "<USER_REQUEST>\n/wiki:wiki-note test\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-28T21:00:05Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 10000,
                    "cache_read_tokens": 2000,
                    "output_tokens": 500,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 wiki.py"}}],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "created_at": "2026-11-28T21:00:08Z",
                    "content": "Command exited with code 127.\nbash: python3: command not found",
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-28T21:00:12Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 12000,
                    "cache_read_tokens": 9000,
                    "output_tokens": 400,
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "python3 wiki.py"}},
                        {"name": "run_command", "args": {"CommandLine": "python3 wiki.py"}},
                    ],
                },
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "created_at": "2026-11-28T21:00:15Z",
                    "content": "Tool execution was canceled",
                },
            ],
        )

        # 2. Codex transcript
        codex_file = logs / "codex" / "2026" / "11" / "28" / "rollout-1.jsonl"
        write_jsonl(
            codex_file,
            [
                {
                    "timestamp": "2026-11-28T20:00:00Z",
                    "type": "session_meta",
                    "payload": {"session_id": "codex-1", "cwd": "/home/ferndq/dev/wiki"},
                },
                {
                    "timestamp": "2026-11-28T20:00:01Z",
                    "type": "turn_context",
                    "payload": {"cwd": "/home/ferndq/dev/wiki", "model": "gpt-5.6-sol"},
                },
                {
                    "timestamp": "2026-11-28T20:00:02Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "fix wiki lint"}]},
                    },
                },
                {
                    "timestamp": "2026-11-28T20:00:03Z",
                    "type": "response_item",
                    "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "pytest"},
                },
                {
                    "timestamp": "2026-11-28T20:00:04Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "call_id": "c1",
                        "output": [{"type": "input_text", "text": "Command exited with code 1\nAssertionError"}],
                    },
                },
                {
                    "timestamp": "2026-11-28T20:00:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 15000,
                                "cached_input_tokens": 10000,
                                "output_tokens": 1200,
                                "total_tokens": 16200,
                            }
                        },
                    },
                },
            ],
        )

        # 3. Pi transcript
        pi_file = logs / "pi" / "--home-ferndq-dev-wiki--" / "2026-11-28_pi1.jsonl"
        write_jsonl(
            pi_file,
            [
                {"type": "session", "id": "pi-1", "timestamp": "2026-11-28T19:00:00Z", "cwd": "/home/ferndq/dev/wiki"},
                {"type": "model_change", "timestamp": "2026-11-28T19:00:01Z", "modelId": "gpt-5.6-terra"},
                {
                    "type": "message",
                    "timestamp": "2026-11-28T19:00:02Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "run wiki index"}]},
                },
                {
                    "type": "message",
                    "timestamp": "2026-11-28T19:00:03Z",
                    "message": {
                        "role": "assistant",
                        "model": "gpt-5.6-terra",
                        "usage": {"input": 500, "cacheWrite": 2000, "cacheRead": 0, "output": 200, "totalTokens": 2700},
                        "content": [{"type": "toolCall", "name": "bash", "arguments": {"cmd": "wiki.py"}}],
                    },
                },
                {
                    "type": "message",
                    "timestamp": "2026-11-28T19:00:04Z",
                    "message": {
                        "role": "toolResult",
                        "toolName": "bash",
                        "isError": True,
                        "content": [{"type": "text", "text": "Permission denied"}],
                    },
                },
            ],
        )

        # 4. Claude transcript (clean run — no errors)
        claude_file = logs / "claude" / "proj-wiki" / "claude-1.jsonl"
        write_jsonl(
            claude_file,
            [
                {
                    "timestamp": "2026-11-28T18:00:00Z",
                    "sessionId": "cl-1",
                    "cwd": "/home/ferndq/dev/wiki",
                    "type": "user",
                    "message": {"role": "user", "content": "check wiki readme"},
                },
                {
                    "timestamp": "2026-11-28T18:00:05Z",
                    "sessionId": "cl-1",
                    "cwd": "/home/ferndq/dev/wiki",
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 1000, "cache_read_input_tokens": 500, "output_tokens": 300},
                        "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "README.md"}}],
                    },
                },
            ],
        )

        # Wire custom logRoots via config.json
        self.cfg_path.write_text(
            json.dumps(
                {
                    "storeDir": str(self.store),
                    "logRoots": {
                        "agy": str(logs / "agy"),
                        "codex": str(logs / "codex"),
                        "pi": str(logs / "pi"),
                        "claude": str(logs / "claude"),
                    },
                }
            ),
            encoding="utf-8",
        )

        dig = sim.build_digest(harness="all", since="all", query="wiki", save=True)
        self.assertEqual(dig["summary"]["matchedSessions"], 4)
        self.assertEqual(dig["summary"]["anomalousSessions"], 3)
        self.assertIn("savedPath", dig)
        self.assertTrue(Path(dig["savedPath"]).is_file())

        by_id = {s["sessionId"]: s for s in dig["sessions"]}
        self.assertEqual(by_id["conv-123"]["toolErrorCount"], 1)
        self.assertEqual(by_id["conv-123"]["consecutiveRetries"], 2)
        self.assertEqual(by_id["conv-123"]["canceledTools"], 1)
        self.assertEqual(by_id["codex-1"]["tokens"]["total"], 16200)
        self.assertEqual(by_id["codex-1"]["toolErrorCount"], 1)
        self.assertEqual(by_id["pi-1"]["toolErrorCount"], 1)
        self.assertEqual(by_id["cl-1"]["anomalies"], [])

        # only_anomalies excludes clean Claude run
        dig_anom = sim.build_digest(harness="all", since="all", query="wiki", only_anomalies=True)
        self.assertEqual(dig_anom["summary"]["matchedSessions"], 3)

    def test_detect_error_ignores_stdout_when_exit_code_zero(self) -> None:
        ok_out = (
            "Created At: 2026-11-28T16:37:57-05:00\n"
            "Command exited with code 0.\n\n"
            "Command output:\n"
            "sample line: Command exited with code 127\n"
        )
        self.assertEqual(sim._detect_error_reason(ok_out), "")
        fail_out = "Command exited with code 127.\n\nCommand output:\npython3: command not found\n"
        self.assertEqual(sim._detect_error_reason(fail_out), "Command exited with code 127")

    def test_install_dry_run(self) -> None:
        res = sim.install_harness(target="all", mode="link", dry_run=True)
        joined = "\n".join(res["actions"])
        self.assertIn("agy:link:", joined)
        self.assertIn("sim-reflect", joined)
        self.assertIn("sim-verify", joined)


if __name__ == "__main__":
    unittest.main()
