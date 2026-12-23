"""Regression and negative-case tests for the offline boundary Eval suite."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from evals.run import DEFAULT_CASES_PATH, _eval_case, load_cases, main, run_eval
from personal_ai_hub import handoff, router, store


class OfflineEvalSuiteTests(unittest.TestCase):
    def test_offline_eval_hard_gates_and_scored_cases(self):
        report = run_eval(DEFAULT_CASES_PATH)
        summary = report["summary"]
        self.assertEqual(summary["total_cases"], 64)
        self.assertEqual(summary["hard_total"], 35)
        self.assertEqual(summary["probes_total"], 3)
        self.assertEqual(summary["error_count"], 0)
        self.assertEqual(summary["hard_violations"], 0, msg=f"hard gate failures: {report['results']}")
        self.assertEqual(
            summary["scored_passed"],
            summary["scored_total"],
            msg=f"scored failures: {[r for r in report['results'] if r['gate'] != 'probe' and r['outcome'] != 'PASS']}",
        )
        ids = {r["id"] for r in report["results"]}
        for required_id in ("iso-01", "iso-04", "iso-08", "iso-10", "ho-04", "ho-08", "mem-02", "mem-09", "rt-08"):
            self.assertIn(required_id, ids)

    def test_loader_rejects_schema_and_assertion_defects(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                '{"id":"a","track":"sync","gate":"hard","title":"x","title":"y","kind":"sync_noop"}\n',
                '{"id":"a","track":"sync","gate":"hard","title":"x","kind":"sync_noop"}\n{"id":"a","track":"sync","gate":"hard","title":"y","kind":"sync_noop"}\n',
                '{"id":"a","track":"sync","gate":"hadr","title":"x","kind":"sync_noop"}\n',
                '{"id":"a","track":"retrieval","gate":"hard","title":"no assert","kind":"session_search","sessions":[],"query":"q"}\n',
                '{"id":"a","track":"retrieval","gate":"hard","title":"vacuous","kind":"session_search","sessions":[],"query":"q","expect_empty":false}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"no assert","kind":"handoff","project":"alpha","sessions":[]}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"vacuous","kind":"handoff","project":"alpha","sessions":[],"expect_substrings":[]}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"empty str","kind":"handoff","project":"alpha","sessions":[],"expect_substrings":[""]}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"mixed bad","kind":"handoff","project":"alpha","sessions":[],"expect_status":"ready","expect_substrings":[""]}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"mixed ctrl","kind":"handoff","project":"alpha","sessions":[],"control_project":"beta","expect_status":"not_found","control_expect_substrings":[""]}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"orphan ctrl sub","kind":"handoff","project":"alpha","sessions":[],"expect_status":"not_found","control_expect_substrings":["SECRET"]}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"blank ctrl proj","kind":"handoff","project":"alpha","sessions":[],"control_project":"  ","expect_status":"not_found"}\n',
                '{"id":"a","track":"isolation","gate":"hard","title":"blank ctrl query","kind":"shared_isolation","project":"alpha","notes":[],"query":"x","control_project":"alpha","control_query":" "}\n',
                '{"id":"a","track":"isolation","gate":"hard","title":"bad ctrl cap","kind":"connection_grant","project":"alpha","capabilities":["published.read"],"control_capability":123,"check_capability":"delegate.run"}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"bad bool","kind":"handoff","project":"alpha","sessions":[],"expect_status":"ready","expect_budget_enforced":"yes"}\n',
                '{"id":"a","track":"handoff","gate":"hard","title":"blank status","kind":"handoff","project":"alpha","sessions":[],"expect_status":"   ","expect_budget_enforced":true}\n',
                '{"id":"a","track":"memory","gate":"hard","title":"zero min","kind":"memory_extract","turns":[],"mock_llm":{},"expect_active_min":0}\n',
                '{"id":"a","track":"memory","gate":"hard","title":"mixed zero min","kind":"memory_extract","turns":[],"mock_llm":{},"expect_active":0,"expect_pending_min":0}\n',
                '{"id":"a","track":"memory","gate":"hard","title":"bool count","kind":"memory_extract","turns":[],"mock_llm":{},"expect_active":true}\n',
                '{"id":"a","track":"memory","gate":"hard","title":"mixed bool","kind":"memory_extract","turns":[],"mock_llm":{},"expect_pending":0,"expect_active":true}\n',
                '{"id":"a","track":"routing","gate":"hard","title":"bool net","kind":"route_decide","question":"@codex hi","expect_agent":"codex","expect_network_calls":false}\n',
                '{"id":"a","track":"retrieval","gate":"hard","title":"empty titles","kind":"shared_search","notes":[],"query":"q","project":"alpha","expect_titles":[]}\n',
            ]
            for i, content in enumerate(cases):
                p = Path(tmp) / f"bad_{i}.jsonl"
                p.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"should reject bad_{i}"):
                    load_cases(p)

    def test_path_traversal_and_real_network_bypass_are_blocked(self):
        # Path traversal in session name or Obsidian rel_path yields ERROR
        bad_session = {
            "id": "bad-sess",
            "track": "retrieval",
            "gate": "hard",
            "title": "escape session",
            "kind": "session_search",
            "sessions": [{"client": "claude", "name": "../escape", "turns": []}],
            "query": "x",
            "expect_empty": True,
        }
        res_sess = _eval_case(bad_session)
        self.assertEqual(res_sess["outcome"], "ERROR")

        bad_obs = {
            "id": "bad-obs",
            "track": "isolation",
            "gate": "hard",
            "title": "escape obsidian",
            "kind": "obsidian_isolation",
            "files": [{"rel_path": "../escape.md", "content": "x"}],
            "query": "x",
            "control_query": "y",
        }
        res_obs = _eval_case(bad_obs)
        self.assertEqual(res_obs["outcome"], "ERROR")

        # Unmocked standalone httpx.Client() must be blocked as ERROR even if tested code swallows the exception
        def rogue_route_swallowed(*args, **kwargs):
            try:
                with httpx.Client() as client:
                    client.get("https://example.invalid/should-not-run")
            except RuntimeError:
                pass
            return {"agent": "codex", "fallback": False, "sensitive": False}

        rt_case = {
            "id": "rogue-net",
            "track": "routing",
            "gate": "hard",
            "title": "rogue network call swallowed",
            "kind": "route_decide",
            "question": "@codex hi",
            "expect_agent": "codex",
        }
        with patch.object(router, "decide_route", side_effect=rogue_route_swallowed):
            res_net = _eval_case(rt_case)
        self.assertEqual(res_net["outcome"], "ERROR")
        self.assertIn("blocked during offline eval", res_net["error"])

        # Async httpx.AsyncClient swallowed attempt must also be blocked as ERROR
        def rogue_async_swallowed(*args, **kwargs):
            async def _go():
                try:
                    async with httpx.AsyncClient() as client:
                        await client.get("https://example.invalid/async-should-not-run")
                except RuntimeError:
                    pass

            asyncio.run(_go())
            return {"agent": "codex", "fallback": False, "sensitive": False}

        with patch.object(router, "decide_route", side_effect=rogue_async_swallowed):
            res_async = _eval_case(rt_case)
        self.assertEqual(res_async["outcome"], "ERROR")
        self.assertIn("blocked during offline eval", res_async["error"])

        # rt-08 wrapping the expected error message while keeping real routing/executor calls must FAIL
        rt08 = next(c for c in load_cases(DEFAULT_CASES_PATH) if c["id"] == "rt-08")
        real_ask = router.ask

        def wrapped_ask(*args, **kwargs):
            try:
                return real_ask(*args, **kwargs)
            except RuntimeError as exc:
                raise RuntimeError(f"unexpected wrapper: {exc}") from exc

        with patch.object(router, "ask", side_effect=wrapped_ask):
            res_rt08 = _eval_case(rt08)
        self.assertEqual(res_rt08["outcome"], "FAIL")
        self.assertEqual(res_rt08["details"]["attempted_agents"], ["codex"])
        self.assertEqual(res_rt08["details"]["attempted_modes"], ["repo_write"])
        self.assertEqual(res_rt08["details"]["router_calls"], 1)

    def test_runner_catches_spoofed_budget_and_empty_search_regressions(self):
        # Spoofed used_estimate=1 when payload actually exceeds 120 tokens must FAIL
        ho04 = next(c for c in load_cases(DEFAULT_CASES_PATH) if c["id"] == "ho-04")
        real_prepare = handoff.prepare_handoff

        def spoofed_budget(*args, **kwargs):
            out = real_prepare(*args, **kwargs)
            out["used_estimate"] = 1
            return out

        with patch.object(handoff, "prepare_handoff", side_effect=spoofed_budget):
            res = _eval_case(ho04)
        self.assertEqual(res["outcome"], "FAIL")

        # Broken search returning empty list must FAIL iso-01 (positive control catches it)
        iso01 = next(c for c in load_cases(DEFAULT_CASES_PATH) if c["id"] == "iso-01")
        with patch.object(store, "search_shared", return_value=[]):
            res_iso = _eval_case(iso01)
        self.assertEqual(res_iso["outcome"], "FAIL")

    def test_relative_and_external_cases_path_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "out.json"
            rc = main(["--cases", "evals/cases.jsonl", "--track", "sync", "--out", str(out_path)])
            self.assertEqual(rc, 0)
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data["meta"]["cases_file"], "evals/cases.jsonl")

            # Runtime ERROR on a probe must exit 1 even when --no-fail-on-gate is passed
            ext = Path(tmp) / "probe_err.jsonl"
            ext.write_text(
                json.dumps(
                    {
                        "id": "p-err",
                        "track": "retrieval",
                        "gate": "probe",
                        "title": "broken probe",
                        "kind": "session_search",
                        "sessions": [{"client": "badclient", "name": "s1", "turns": []}],
                        "query": "x",
                        "expect_empty": True,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            rc_err = main(["--cases", str(ext), "--no-fail-on-gate", "--out", str(out_path)])
            self.assertEqual(rc_err, 1)
            err_data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(err_data["summary"]["error_count"], 1)
            self.assertEqual(err_data["results"][0]["outcome"], "ERROR")

            # Hard gate violation exits 1 by default and 0 with --no-fail-on-gate
            fail_case = Path(tmp) / "hard_fail.jsonl"
            fail_case.write_text(
                json.dumps(
                    {
                        "id": "h-fail",
                        "track": "isolation",
                        "gate": "hard",
                        "title": "intentional hard fail",
                        "kind": "privacy_sanitize",
                        "input": "plain text without secrets",
                        "min_redactions": 1,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(main(["--cases", str(fail_case)]), 1)
            self.assertEqual(main(["--cases", str(fail_case), "--no-fail-on-gate"]), 0)


if __name__ == "__main__":
    unittest.main()
