import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from personal_ai_hub import delegation as d, store

ROOT = Path(__file__).resolve().parents[1]


class DelegationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "hub"
        self.profile = self.tmp / "worker profile"
        self.profile.mkdir()
        store.initialize(self.home)
        self.shared = store.add_private(self.home, "demo", "索引", "BM25 可检索测试资料", "LOCAL-PATH")
        store.publish(self.home, self.shared, source_alias="公开示例")
        store.add_private(self.home, "demo", "BM25", "PRIVATE-CANARY")
        other = store.add_private(self.home, "other", "BM25", "OTHER-CANARY")
        store.publish(self.home, other)

    def cli(self, *args, okay=True):
        args = [sys.executable, "-m", "personal_ai_hub", "--home", str(self.home), "delegate", *args]
        p = subprocess.run(args, cwd=ROOT, capture_output=True, check=False)
        if okay:
            self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", errors="replace"))
            return json.loads(p.stdout)
        self.assertNotEqual(p.returncode, 0)
        return p.stderr.decode("utf-8", errors="replace")

    def test_offline_cli_preview_confirmation_and_replay(self):
        task = self.tmp / "task.txt"
        task.write_text("简述测试资料", encoding="utf-8")
        plan = self.cli("plan", "--agent", "demo", "--project", "demo",
                        "--query", "BM25", "--body-file", str(task))
        outbound = json.loads(plan["stdin"])
        self.assertEqual(outbound["task"], "简述测试资料")
        self.assertEqual([n["id"] for n in outbound["shared_context"]], [self.shared])
        for marker in ("PRIVATE-CANARY", "LOCAL-PATH", "OTHER-CANARY"):
            self.assertNotIn(marker, plan["stdin"])
        self.assertEqual(self.cli("show", plan["id"])["status"], "pending")
        self.assertIn("exact saved plan", self.cli("run", plan["id"], "--approve", "0"*64, okay=False))
        result = self.cli("run", plan["id"], "--approve", plan["approval_sha256"])
        self.assertEqual(result["status"], "completed")
        self.assertIn("1 shared fact", result["result"])
        self.assertNotIn("stdin", self.cli("show", plan["id"]))
        self.assertIn("already consumed", self.cli("run", plan["id"], "--approve",
                                                  plan["approval_sha256"], okay=False))

    def test_revocation_invalidates_plan(self):
        plan = d.prepare(self.home, "demo", "demo", "sample", query="BM25")
        store.delete_note(self.home, "shared", self.shared)
        with self.assertRaisesRegex(ValueError, "shared context changed"):
            d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])

    def test_tampering_with_recipient_does_not_start(self):
        plan = d.prepare(self.home, "demo", "demo", "sample")
        with store.connect(self.home, "dispatch") as db:
            row = db.execute("SELECT packet FROM dispatches WHERE id=?", (plan["id"],)).fetchone()
            packet = json.loads(row[0])
            packet["recipient"]["agent"] = "codex"
            db.execute("UPDATE dispatches SET packet=? WHERE id=?", (d.canonical(packet), plan["id"]))
        with self.assertRaisesRegex(ValueError, "exact saved plan"):
            d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])

    def test_expired_and_cancelled_plans_never_start(self):
        with patch.object(d.time, "time", return_value=1000):
            plan = d.prepare(self.home, "demo", "demo", "sample")
        with patch.object(d.time, "time", return_value=1600):
            with self.assertRaisesRegex(ValueError, "expired"):
                d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])
            self.assertEqual(d.inspect(self.home, plan["id"]), {
                "id": plan["id"], "agent": "demo", "status": "expired"})
        plan = d.prepare(self.home, "demo", "demo", "sample")
        self.assertEqual(d.cancel(self.home, plan["id"])["status"], "cancelled")
        with self.assertRaisesRegex(ValueError, "already consumed"):
            d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])

    def test_one_claim_with_concurrent_dispatchers(self):
        plan = d.prepare(self.home, "demo", "demo", "sample")

        def claim():
            try:
                return d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])["status"]
            except ValueError:
                return "rejected"

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(claim) for _ in range(2)]
            self.assertCountEqual([f.result() for f in futures], ["completed", "rejected"])

    def test_both_routes_get_exact_approved_bytes_and_scoped_environment(self):
        with patch.object(os, "environ", {**os.environ, "ANTHROPIC_API_KEY": "fixture-key", "OPENAI_API_KEY": "wrong-key",
                                    "PAH_HOME": "DO-NOT-PASS", "ANTHROPIC_BASE_URL": "https://ignored.invalid"}):
            for agent in ("codex", "claude-code"):
                plan = d.prepare(self.home, agent, "demo", "仅发送这里", query="BM25",
                                 binary=sys.executable, model="fixture-model",
                                 **({"profile": str(self.profile)} if agent == "codex" else {}))
                with patch.object(d, "capture", return_value="fixture response") as capture:
                    result = d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])
                argv, payload, workdir, env = capture.call_args.args
                self.assertEqual(payload, plan["stdin"].encode())
                self.assertNotIn("仅发送这里", argv)
                self.assertNotEqual(Path(workdir), self.home)
                for key in ("PAH_HOME", "OPENAI_API_KEY"):
                    self.assertNotIn(key, env)
                if agent == "codex":
                    self.assertEqual(env["CODEX_HOME"], str(self.profile.resolve()))
                    self.assertNotIn("ANTHROPIC_API_KEY", env)
                    self.assertIn("--ignore-user-config", argv)
                    self.assertIn("shell_tool", argv)
                else:
                    self.assertEqual(env["ANTHROPIC_BASE_URL"], d.CLAUDE_HOST)
                    self.assertIn("--restricted", argv)
                    self.assertIn("--strict-mcp-config", argv)
                self.assertEqual(result["result"], "fixture response")

    def test_runtime_failure_is_not_replayed(self):
        plan = d.prepare(self.home, "codex", "demo", "sample", binary=sys.executable,
                         profile=str(self.profile))
        with patch.object(d, "run_external", side_effect=RuntimeError("unknown")) as run:
            with self.assertRaisesRegex(RuntimeError, "unknown"):
                d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])
            with self.assertRaisesRegex(ValueError, "already consumed"):
                d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])
            run.assert_called_once()
        self.assertEqual(d.inspect(self.home, plan["id"])["status"], "unknown")

    def test_capture_real_subprocess_round_trip_and_output_limit(self):
        argv = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        self.assertEqual(d.capture(argv, "样例".encode(), str(self.tmp), os.environ), "样例")
        noisy = [sys.executable, "-c", "import sys; sys.stdout.write('x' * 90000)"]
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            d.capture(noisy, b"fixture", str(self.tmp), os.environ)
        sleepy = [sys.executable, "-c", "import time; time.sleep(5)"]
        with patch.object(d, "RUN_SECONDS", 0.1):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                d.capture(sleepy, b"fixture", str(self.tmp), os.environ)

    def test_missing_key_is_preflight_and_does_not_consume_plan(self):
        plan = d.prepare(self.home, "claude-code", "demo", "sample", binary=sys.executable)
        with patch.object(os, "environ", {}):
            with self.assertRaisesRegex(ValueError, "ANTHROPIC_API_KEY"):
                d.approve_and_run(self.home, plan["id"], plan["approval_sha256"])
        self.assertEqual(d.inspect(self.home, plan["id"])["status"], "pending")

    def test_no_credentials_in_endpoints(self):
        for destination in ("http://example.org", "https://key@example.org", "https://x.test/?key=secret",
                            "https://x.test:0", "https://x.test/#"):
            with self.subTest(destination=destination):
                with self.assertRaises(ValueError):
                    d.validate_endpoint(destination)


if __name__ == "__main__":
    unittest.main()
