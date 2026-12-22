"""Offline PAH-01 baseline. Run with python -m unittest discover -s tests -p test_context_baseline.py."""
import json
import multiprocessing
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from personal_ai_hub import episodes


def write_log(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join((json.dumps(row, ensure_ascii=False) + "\n").encode() for row in rows))


def stamp(i):
    return f"2026-01-01T00:00:0{i}Z"


def seed(root):
    roots = {kind: root / kind for kind in ("agy", "claude", "codex")}
    logs = roots["agy"] / "a" / ".system_generated" / "logs"
    user = {"type": "USER_INPUT", "content": "检索 baseline", "created_at": stamp(1)}
    write_log(logs / "transcript_full.jsonl", user)
    write_log(logs / "transcript.jsonl", user,
              {"type": "PLANNER_RESPONSE", "content": "baseline 回答", "created_at": stamp(2)})
    for i in (3, 4):
        write_log(roots["claude"] / f"b{i}.jsonl",
                  {"type": "user", "cwd": "D:/demo", "timestamp": stamp(i),
                   "message": {"content": "检索 baseline"}})
    write_log(roots["codex"] / "rollout.jsonl",
              {"type": "session_meta", "payload": {"id": "c", "cwd": "D:/demo"}},
              {"type": "response_item", "timestamp": stamp(5),
               "payload": {"type": "message", "role": "user",
                           "content": [{"type": "input_text", "text": "baseline 原始需求"}]}})
    return roots


def measure_sync(home, roots, force=False):
    with closing(episodes.open_episodes_db(home)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS writes (turn_id TEXT);
            DELETE FROM writes;
            CREATE TRIGGER IF NOT EXISTS count_insert AFTER INSERT ON turns
            BEGIN INSERT INTO writes VALUES(new.id); END;
        """)
        stats = episodes.sync_episodes(home, roots=roots, force=force)
        writes = db.execute("SELECT count(*) FROM writes").fetchone()[0]
    return {"candidates": stats["scanned_files"], "parser_input_bytes": stats["parser_input_bytes"], "turn_inserts": writes}


def snapshot(home):
    with closing(episodes.open_episodes_db(home)) as db:
        return [tuple(row) for row in db.execute("""
            SELECT session_id, turn_index, role, content, ts, cwd
            FROM turns JOIN episode_sources USING(session_id) ORDER BY session_id, turn_index
        """)]


def concurrent_refresh(home, roots, ready, proceed, crash):
    original = episodes.parse_claude_session

    def paused(path, gatekeeper, **kwargs):
        ready.set()
        if crash:
            import os
            os._exit(73)
        if not proceed.wait(10):
            raise RuntimeError("test barrier timeout")
        return original(path, gatekeeper, **kwargs)

    with patch.object(episodes, "parse_claude_session", paused):
        episodes.sync_episodes(home, roots=roots)


class ContextBaseline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "hub"

    def test_review_purge_deleted_items(self):
        from personal_ai_hub import lifecycle, memory_consolidator as memory

        roots = seed(self.root)
        episodes.sync_episodes(self.home, roots=roots)
        sid = "claude:b3"
        with closing(memory._open_mem_db(self.home)) as db, db:
            db.executemany("""INSERT INTO memory_items(id,kind,content,norm_content,source_session_id,created_at,updated_at)
                              VALUES(?,'fact','example','example',?,'','')""",
                           [("direct", sid), ("linked", ""), ("other", "claude:b4")])
            db.execute("INSERT INTO memory_evidence VALUES('linked',?,0,'quote')", (sid,))
            db.execute("DELETE FROM memory_items")
        (roots["claude"] / "b3.jsonl").unlink()
        episodes.sync_episodes(self.home, roots=roots)
        key = lifecycle.marker(sid)
        preview = lifecycle.manage(self.home, "purge", key)
        lifecycle.manage(self.home, "purge", key, confirm=True)
        with closing(episodes.open_episodes_db(self.home)) as db:
            self.assertEqual({r[0] for r in db.execute("SELECT item FROM revisions")}, {"other"})
        self.assertCountEqual(preview["affected"], ["direct", "linked"])

    def test_review_undo_checks_earlier_sources(self):
        from personal_ai_hub import lifecycle, memory_consolidator as memory, revisions

        roots = seed(self.root)
        episodes.sync_episodes(self.home, roots=roots)
        with closing(memory._open_mem_db(self.home)) as db, db:
            db.execute("""INSERT INTO memory_items(id,kind,content,norm_content,source_session_id,created_at,updated_at)
                          VALUES('item','fact','old','old','claude:b3','','')""")
            db.execute("UPDATE memory_items SET content='new',norm_content='new',source_session_id='claude:b4'")
        (roots["claude"] / "b3.jsonl").unlink()
        episodes.sync_episodes(self.home, roots=roots)
        for version in (None, 2):
            with self.assertRaisesRegex(ValueError, "source unavailable"):
                revisions.undo(self.home, "item", version)
        lifecycle.manage(self.home, "purge", lifecycle.marker("claude:b3"), confirm=True)
        with closing(episodes.open_episodes_db(self.home)) as db:
            self.assertEqual(db.execute("SELECT content FROM memory_items WHERE id='item'").fetchone()[0], "new")

    def test_review_snapshot_pagination(self):
        import asyncio
        from personal_ai_hub import server

        state = episodes.sync_episodes(self.home, roots=seed(self.root))
        with closing(episodes.open_episodes_db(self.home)) as db, db:
            db.execute("UPDATE index_state SET indexed_at='2020-01-01T00:00:00+00:00'")
        mcp = server.build_assistant_server(self.home)
        with patch.object(episodes, "discover_default_log_roots", return_value={}) as discover:
            result = asyncio.run(mcp.call_tool("get_session_turns", {
                "session_id": "agy:a", "generation": state["generation"], "turn_index": 1}))
            self.assertIn("baseline", str(result))
            discover.assert_not_called()

    def test_review_doctor_alias_and_stderr(self):
        import subprocess
        import sys
        from personal_ai_hub import auth_policy, executors

        cfg = auth_policy.RuntimeConfig()
        with patch.object(auth_policy, "load_runtime_config", return_value=cfg), \
                patch.object(episodes, "discover_default_log_roots", return_value=seed(self.root)), \
                patch.object(executors.shutil, "which", side_effect={"antigravity": sys.executable}.get), \
                patch.object(executors.subprocess, "run") as run:
            detected = executors.doctor(self.home, probe=True)["clients"]["agy"]
            run.assert_not_called()
            cfg.providers.antigravity_binary = sys.executable
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"Version 1.2.3")
            probed = executors.doctor(self.home, probe=True)["clients"]["agy"]
            self.assertEqual((detected["path"], probed["version"]), (sys.executable, "1.2.3"))

    def test_full_parse_and_search(self):
        roots = seed(self.root)
        with patch.object(episodes, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
            episodes.record_web_episode(self.home, client="demo", project="p", title="web", text="网页")
            episodes.record_routed_episode(self.home, agent="demo", project="p", question="路由", answer="答复")
        report = {"initial": measure_sync(self.home, roots)}
        self.assertEqual(report["initial"], {
            "candidates": 4, "parser_input_bytes": sum(p.stat().st_size for p in self.root.rglob("*.jsonl")),
            "turn_inserts": 5,
        })
        for phase in ("cold", "hot"):
            start = perf_counter_ns()
            hits = episodes.search_sessions(self.home, "baseline")
            report[phase + "_ms"] = (perf_counter_ns() - start) / 1e6
            report["top5"] = [(m["session_id"], m["turn_index"]) for m in hits]
            self.assertEqual(report["top5"], [
                ("codex:c", 0), ("claude:b4", 0), ("claude:b3", 0), ("agy:a", 1), ("agy:a", 0)])
        before = snapshot(self.home)
        self.assertEqual(before[:5], [
            ("agy:a", 0, "user", "检索 baseline", stamp(1), ""),
            ("agy:a", 1, "assistant", "baseline 回答", stamp(2), ""),
            ("claude:b3", 0, "user", "检索 baseline", stamp(3), "D:/demo"),
            ("claude:b4", 0, "user", "检索 baseline", stamp(4), "D:/demo"),
            ("codex:c", 0, "user", "baseline 原始需求", stamp(5), "D:/demo"),
        ])
        self.assertEqual([row[0] for row in before[5:]], ["hub:2026-01-01:p"] * 2 + ["web:2026-01-01:p"] * 2)
        report["unchanged"] = measure_sync(self.home, roots)
        self.assertEqual(report["unchanged"], {"candidates": 4, "parser_input_bytes": 0, "turn_inserts": 0})
        report["rebuild"] = measure_sync(self.home, roots, force=True)
        self.assertEqual(report["rebuild"], report["initial"])
        self.assertEqual(snapshot(self.home), before)
        print(json.dumps(report))

    def test_handoff_and_doctor(self):
        from personal_ai_hub import auth_policy, executors, handoff
        from personal_ai_hub.privacy import estimate_tokens
        roots = seed(self.root)
        project = self.root / "project"
        project.mkdir()
        auth_policy.register_project_source(self.home, "demo", str(project))
        write_log(roots["claude"] / "work.jsonl", *[
            {"type": role, "cwd": str(project), "timestamp": stamp(i), "message": {"content": content}}
            for i, (role, content) in enumerate([("user", "目标" + "😄" * 5000), ("assistant", "中间"),
                                                 ("user", "改口"), ("assistant", "测试通过")])])
        measure_sync(self.home, roots)
        with patch("subprocess.Popen", side_effect=AssertionError), patch("httpx.Client.send", side_effect=AssertionError), \
                patch("personal_ai_hub.memory_consolidator._open_mem_db", side_effect=AssertionError):
            result = handoff.prepare_handoff(self.home, "demo", query="目标", max_tokens=120)
            text = "\n\n".join(section["text"] for section in result["sections"])
            self.assertIn("目标", text)
            self.assertIn("改口", text)
            self.assertNotIn("中间", text)
            self.assertLessEqual(estimate_tokens(text), 120)
            self.assertEqual(result["tool_evidence"], "unavailable")
            self.assertEqual(handoff.prepare_handoff(self.home, "demo", query="目标", max_tokens=1)["status"],
                             "incomplete")
            self.assertEqual(handoff.prepare_handoff(self.home, "demo", query="目标",
                                                     exclude_session_id="claude:work")["status"], "not_found")
            with patch.object(episodes, "discover_default_log_roots", return_value=roots):
                status = executors.doctor(self.home)
                self.assertEqual(status["clients"]["codex"]["version"], "unverified")

    def test_memory_undo(self):
        from personal_ai_hub import memory_consolidator as memory, revisions
        with closing(memory._open_mem_db(self.home)) as db, db:
            db.execute("""INSERT INTO memory_items(id,kind,content,norm_content,status,created_at,updated_at)
                          VALUES('item','fact','example','example','pending','','')""")
        memory.review_inference(self.home, "item", approve=True)
        self.assertEqual(revisions.undo(self.home, "item")["expected_version"], 2)
        with self.assertRaises(ValueError):
            revisions.undo(self.home, "item", 1)
        revisions.undo(self.home, "item", 2)
        log = revisions.history(self.home, "item")
        self.assertEqual([r["actor"] for r in log], ["extracted", "approval", "undo"])
        self.assertEqual(log[-1]["data"]["status"], "pending")

    def test_quarantine_and_expiry(self):
        from personal_ai_hub import lifecycle
        roots = seed(self.root)
        measure_sync(self.home, roots)
        claude = roots["claude"]
        claude.rename(self.root / "offline")
        episodes.sync_episodes(self.home, roots=roots)
        self.assertFalse(lifecycle.manage(self.home, "list"))
        (self.root / "offline").rename(claude)
        (claude / "b3.jsonl").unlink()
        with patch.object(lifecycle.time, "time", return_value=100):
            episodes.sync_episodes(self.home, roots=roots)
        key = lifecycle.marker("claude:b3")
        self.assertFalse(episodes.get_session_turns(self.home, "claude:b3", auto_sync=False)["found"])
        with patch.object(lifecycle.time, "time", return_value=100 + 29 * 86400):
            self.assertTrue(lifecycle.manage(self.home, "list")[0]["recoverable"])
        with patch.object(lifecycle.time, "time", return_value=100 + 30 * 86400):
            with self.assertRaises(ValueError):
                lifecycle.manage(self.home, "restore", key, confirm=True)
            episodes.sync_episodes(self.home, roots=roots)
        seed(self.root)
        episodes.sync_episodes(self.home, roots=roots, force=True)
        self.assertFalse(episodes.get_session_turns(self.home, "claude:b3", auto_sync=False)["found"])

    def test_cleanup_failure_and_repair(self):
        from personal_ai_hub import lifecycle, memory_consolidator as memory, revisions
        roots = seed(self.root)
        measure_sync(self.home, roots)
        with closing(memory._open_mem_db(self.home)) as db, db:
            db.execute("""INSERT INTO memory_items(id,kind,content,norm_content,source_session_id,created_at,updated_at)
                          VALUES('i','fact','hidden-needle','needle','claude:b3','','')""")
        (roots["claude"] / "b3.jsonl").unlink()
        with patch.object(memory, "render_all_markdown", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                episodes.sync_episodes(self.home, roots=roots)
        with self.assertRaises(RuntimeError):
            memory.read_core_memory(self.home)
        self.assertFalse(memory.search_memory_items(self.home, "hidden-needle"))
        self.assertNotIn("hidden-needle", str(revisions.history(self.home, "i")))
        episodes.sync_episodes(self.home, roots=roots)
        lifecycle.manage(self.home, "purge", lifecycle.marker("claude:b3"), confirm=True)
        self.assertFalse(revisions.history(self.home, "i"))
        with closing(episodes.open_episodes_db(self.home)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM retired_turns").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM turns_fts").fetchone()[0], 4)

    def test_restore_preflight_rejects_old_grants_and_sessions(self):
        from personal_ai_hub import auth_policy, lifecycle, store

        store.initialize(self.home)
        roots = seed(self.root)
        measure_sync(self.home, roots)
        grant = auth_policy.issue_connection(self.home, "test", "demo")
        restored = self.root / "backup"
        restored.mkdir()
        for name in ("auth.sqlite3", "episodes.sqlite3"):
            with closing(sqlite3.connect(self.home / name)) as db, closing(sqlite3.connect(restored / name)) as dest:
                db.backup(dest)
        self.assertTrue(lifecycle.check_restore(self.home, restored)["offline_only"])
        auth_policy.manage_connection(self.home, "revoke", grant["connection_id"])
        (roots["claude"] / "b3.jsonl").unlink()
        episodes.sync_episodes(self.home, roots=roots)
        with self.assertRaisesRegex(ValueError, "connections.*retired_sources"):
            lifecycle.check_restore(self.home, restored)

    def test_old_task_store_and_retry(self):
        from personal_ai_hub import tasks
        self.home.mkdir()
        with closing(sqlite3.connect(self.home / "tasks.sqlite3")) as db:
            db.executescript("""
                CREATE TABLE routed_tasks(task_id TEXT PRIMARY KEY,status TEXT,question TEXT,project TEXT,
                    agent TEXT,route_json TEXT,context_json TEXT,answer TEXT,error TEXT,episode_session_id TEXT,
                    created_at TEXT, updated_at TEXT);
                INSERT INTO routed_tasks VALUES('old','running','test',NULL,NULL,'{}','{}','','','','','');
            """)
        with patch.object(tasks, "TASKS_SCHEMA", tasks.TASKS_SCHEMA + "\nINVALID;"):
            with self.assertRaises(sqlite3.OperationalError):
                tasks._open_db(self.home)
        for _ in range(2):
            self.assertEqual(tasks.get_task(self.home, "old")["status"], "unknown")
            self.assertEqual(tasks.get_task(self.home, "old", owner="new")["status"], "not_found")

    def test_route_budget_and_retryable_index_errors(self):
        from personal_ai_hub import auth_policy, router
        project = self.root / "demo"
        project.mkdir()
        auth_policy.register_project_source(self.home, "demo", str(project))
        cfg = auth_policy.load_runtime_config(self.home, include_env=False)
        with patch.object(router.memory_consolidator, "recall_for_turn", return_value={"prompt": "偏好" * 5000}), \
                patch.object(router, "inspect_git_repo") as git:
            git.return_value.format_compact.return_value = "branch-demo"
            text, report = router.gather_context(self.home, cfg, {"project": "demo", "question": "当前 Git 分支"})
            self.assertIn("branch-demo", text)
            self.assertLessEqual(report["used_estimate"], 800)
            self.assertTrue(report["omitted"])
        roots = seed(self.root)
        with patch.object(episodes, "parse_codex_session", side_effect=OSError("offline")) as parser:
            for _ in range(4):
                self.assertTrue(episodes.sync_episodes(self.home, roots=roots)["warnings"])
            self.assertEqual(parser.call_count, 3)
        self.assertFalse(episodes.sync_episodes(self.home, roots=roots, force=True)["warnings"])

    def test_cross_process_refresh_and_crash(self):
        roots = seed(self.root)
        episodes.sync_episodes(self.home, roots=roots)
        ctx = multiprocessing.get_context("spawn")
        ready, proceed = ctx.Event(), ctx.Event()
        target = roots["claude"] / "b3.jsonl"
        with target.open("ab") as stream:
            stream.write(b'{"type":"user","timestamp":"2026-01-01T00:00:09Z","message":{"content":"resume"}}\n')
        for crash in (True, False):
            ready.clear()
            child = ctx.Process(target=concurrent_refresh, args=(self.home, roots, ready, proceed, crash))
            child.start()
            try:
                self.assertTrue(ready.wait(15))
                if not crash:
                    with closing(sqlite3.connect(self.home / "refresh.sqlite3", timeout=0)) as db:
                        with self.assertRaises(sqlite3.OperationalError):
                            db.execute("BEGIN IMMEDIATE")
                    self.assertFalse(episodes.search_sessions(self.home, "resume"))
                    proceed.set()
                    episodes.sync_episodes(self.home, roots=roots)
            finally:
                proceed.set()
                child.join(15)
            self.assertEqual(child.exitcode, 73 if crash else 0)
            if crash:
                proceed.clear()
                self.assertFalse(episodes.search_sessions(self.home, "resume"))
        self.assertEqual(len(episodes.search_sessions(self.home, "resume")), 1)
        before = snapshot(self.home)
        episodes.sync_episodes(self.home, roots=roots, force=True)
        self.assertEqual(snapshot(self.home), before)

    def test_batch_missing_needs_confirmation(self):
        from personal_ai_hub import lifecycle
        roots = seed(self.root)
        measure_sync(self.home, roots)
        for path in roots["claude"].glob("*.jsonl"):
            path.unlink()
        report = episodes.sync_episodes(self.home, roots=roots)
        self.assertEqual(set(report["unchecked"]), {"claude:b3", "claude:b4"})
        self.assertEqual(lifecycle.manage(self.home, "list"), [])
        episodes.sync_episodes(self.home, roots=roots, confirmed_missing="claude:b4")
        self.assertEqual([i["session_id"] for i in lifecycle.manage(self.home, "list")], ["claude:b4"])
        write_log(roots["claude"] / "b4.jsonl", {"type": "user", "message": {"content": "replacement"}})
        with self.assertRaises(ValueError):
            lifecycle.manage(self.home, "restore", lifecycle.marker("claude:b4"), confirm=True)

    def test_undo_markdown_failure_and_manual_protection(self):
        from personal_ai_hub import auth_policy, memory_consolidator as memory, revisions, store

        store.initialize(self.home)
        vault = self.root / "vault"
        vault.mkdir()
        auth_policy.add_obsidian_dir(self.home, str(vault))
        with closing(memory._open_mem_db(self.home)) as db, db:
            db.execute("""INSERT INTO memory_items(id,kind,content,norm_content,status,created_at,updated_at)
                          VALUES('abcd1234','fact','example','example','pending','','')""")
        memory.review_inference(self.home, "abcd1234", approve=True)
        with patch.object(memory, "render_all_markdown", side_effect=OSError("disk full")):
            result = revisions.undo(self.home, "abcd1234", 2)
        self.assertIn("warning", result)
        memory.absorb_obsidian_edits(self.home)
        self.assertEqual(len(revisions.history(self.home, "abcd1234")), 3)
        with closing(memory._open_mem_db(self.home)) as db, db:
            self.assertFalse(db.execute("SELECT 1 FROM render_pending").fetchone())
            db.execute("UPDATE memory_items SET origin='manual',content='edited' WHERE id='abcd1234'")
        with self.assertRaises(ValueError):
            revisions.undo(self.home, "abcd1234", 4)

    def test_restore_verified_original(self):
        from personal_ai_hub import lifecycle
        roots = seed(self.root)
        measure_sync(self.home, roots)
        path = roots["claude"] / "b3.jsonl"
        moved = self.root / "saved"
        path.rename(moved)
        episodes.sync_episodes(self.home, roots=roots)
        moved.rename(path)
        lifecycle.manage(self.home, "restore", lifecycle.marker("claude:b3"), confirm=True)
        episodes.sync_episodes(self.home, roots=roots)
        self.assertTrue(episodes.get_session_turns(self.home, "claude:b3", auto_sync=False)["found"])

    def test_generated_content_recovery_after_each_cleanup_stage(self):
        from personal_ai_hub import auth_policy, lifecycle, memory_consolidator as memory, obsidian_index, store

        for module, stage in ((memory, "absorb_obsidian_edits"), (lifecycle, "_remove_summaries"),
                              (memory, "render_all_markdown"), (obsidian_index, "sync_obsidian_index")):
            with self.subTest(stage=stage):
                base = self.root / stage
                home, vault = base / "hub", base / "vault"
                vault.mkdir(parents=True)
                store.initialize(home)
                auth_policy.add_obsidian_dir(home, str(vault))
                roots = seed(base)
                episodes.sync_episodes(home, roots=roots)
                sid = "claude:b3"
                directory = vault / "_ai_memory"
                digest = memory._append_session_summary(directory, session_id=sid, kind="claude",
                    date_str="2026-01-01", topic="test", project=None, bullets=["summaryneedle"], carryover=[])
                with closing(memory._open_mem_db(home)) as db, db:
                    db.execute("INSERT INTO summary_evidence VALUES(?,?,?)", (sid, "2026-01", digest))
                    db.execute("""INSERT INTO memory_items(id,kind,content,norm_content,source_session_id,created_at,updated_at)
                                  VALUES('a123abcd','fact','memoryneedle','memoryneedle',?,'','')""", (sid,))
                memory.render_all_markdown(home)
                (vault / "owner.md").write_text("manualtext", encoding="utf-8")
                self.assertTrue(obsidian_index.search_obsidian(home, [str(vault)], "summaryneedle"))
                (roots["claude"] / "b3.jsonl").unlink()
                with patch.object(module, stage, side_effect=OSError("interrupted")):
                    with self.assertRaises(OSError):
                        episodes.sync_episodes(home, roots=roots)
                with self.assertRaises(RuntimeError):
                    obsidian_index.search_obsidian(home, [str(vault)], "summaryneedle", auto_sync=False)
                self.assertFalse(episodes.get_session_turns(home, sid, auto_sync=False)["found"])
                episodes.sync_episodes(home, roots=roots)
                lifecycle.manage(home, "purge", lifecycle.marker(sid), confirm=True)
                for word in ("summaryneedle", "memoryneedle"):
                    self.assertFalse(obsidian_index.search_obsidian(home, [str(vault)], word, auto_sync=False))
                    self.assertFalse(any(word in p.read_text(encoding="utf-8") for p in vault.rglob("*.md")))
                self.assertTrue(obsidian_index.search_obsidian(home, [str(vault)], "manualtext", auto_sync=False))

    def test_large_append_and_transaction_rollback(self):
        roots = seed(self.root)
        log = roots["claude"] / "b3.jsonl"
        with log.open("ab") as stream:
            padding = b'{"type":"noise"}'
            stream.write(padding.ljust(1023) + b"\n")
            stream.write((padding.ljust(1023) + b"\n") * (30 * 1024 - 1))
        measure_sync(self.home, roots)
        old_size = log.stat().st_size
        with log.open("ab") as stream:
            stream.write(b'{"type":"user","message":{"content":"suffix"}}'.ljust(2047) + b"\n")
        with closing(episodes.open_episodes_db(self.home)) as db:
            db.execute("""CREATE TRIGGER fail_cursor BEFORE INSERT ON read_cursors
                          BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                measure_sync(self.home, roots)
            db.execute("DROP TRIGGER fail_cursor")
        self.assertFalse(episodes.search_sessions(self.home, "suffix"))
        result = episodes.sync_episodes(self.home, roots=roots)
        self.assertEqual(result["parser_input_bytes"], 2048)
        self.assertEqual(result["prefix_check_bytes"], old_size)
        self.assertEqual(len(episodes.search_sessions(self.home, "suffix")), 1)
        self.assertEqual(measure_sync(self.home, roots)["turn_inserts"], 0)

    def test_quality_corpus(self):
        queries = ["配置", "检索", "合并", "断点续传", "整理进度", "回滚", "缓存", "超时",
                   "handoff", "stream", "lease", "snapshot", "queue", "retry", "console", "sqlite",
                   "sync_episodes", "open_db", "task_id", "session_id"]
        roots = seed(self.root)
        for i, query in enumerate(queries):
            row = {"type": "user", "timestamp": stamp(3), "message": {"content": f"demo {query}"}}
            write_log(roots["claude"] / f"q{i}.jsonl", row, row)
        measure_sync(self.home, roots)
        found = repeated = total = 0
        for i, query in enumerate(queries):
            ids = [hit["session_id"] for hit in episodes.search_sessions(self.home, query, group_by="session")]
            found += f"claude:q{i}" in ids
            repeated += len(ids) - len(set(ids))
            total += len(ids)
        self.assertEqual((found, repeated), (len(queries), 0))
        print(json.dumps({"top5_recall": found / len(queries), "duplicate_rate": repeated / total}))

    def test_offline_ranking_variants(self):
        from difflib import get_close_matches
        from math import log1p

        # Deliberately ambiguous lexical matches. No ranking change is enabled by this experiment.
        docs = [
            ("task_id", "retire task id", 3),
            ("manual", "task_id", 70),
            ("queue", "slow queue", 1),
            ("snapshot", "queue snapshot", 40),
            ("队列", "会话 迁移", 2),
            ("历史", "会话迁移", 45),
        ]
        queries = [("task_id", 0), ("queue", 2), ("snapshot", 3), ("会话迁移", 5), ("snaphot", 3)]
        scores = {}
        for variant in ("body", "title", "phrase", "length", "spelling"):
            wins = 0
            for query, target in queries:
                if variant == "spelling":
                    close = get_close_matches(query, [doc[0] for doc in docs], n=1, cutoff=0.8)
                    query = close[0] if close else query
                def score(i):
                    title, body, length = docs[i]
                    return (int(query.replace("_", " ") in body.replace("_", " "))
                            + int(variant == "title" and query == title)
                            + int(variant == "phrase" and query in body)
                            - (0.02 * log1p(length) if variant == "length" else 0))
                wins += max(range(len(docs)), key=score) == target
            scores[variant] = wins
        self.assertGreater(scores["spelling"], scores["body"])
        print(json.dumps({"offline_top1_of_five": scores}))

    def test_capacity_cancellation_and_revocation(self):
        import threading
        import time
        from personal_ai_hub import auth_policy, store, tasks

        store.initialize(self.home)
        cid = auth_policy.issue_connection(self.home, "demo", "demo", ["delegate.run"])["connection_id"]
        release = threading.Event()
        started = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(5)
            return {"answer": "finished"}

        with patch.object(tasks, "MAX_WORKERS", 1), patch.object(tasks, "MAX_QUEUED", 1), \
                patch.object(tasks.router, "ask", side_effect=slow), \
                patch("personal_ai_hub.executors.execute_routed_task") as executor:
            first = tasks.submit_routed_task(self.home, "first", wait_sec=0)
            try:
                self.assertTrue(started.wait(2))
                queued = tasks.submit_routed_task(self.home, "second", wait_sec=0)
                self.assertEqual(tasks.submit_routed_task(self.home, "third", wait_sec=0)["status"], "busy")
                self.assertEqual(tasks.cancel(self.home, queued["task_id"])["status"], "cancelled")
                pending = tasks.submit_routed_task(self.home, "remote", project="demo", owner=cid, scoped=True, wait_sec=0)
                self.assertEqual(tasks.get_task(self.home, pending["task_id"], owner="other")["status"], "not_found")
                auth_policy.manage_connection(self.home, "revoke", cid)
            finally:
                release.set()
            for _ in range(60):
                if tasks.get_task(self.home, pending["task_id"])["status"] == "failed":
                    break
                time.sleep(0.05)
            self.assertEqual(tasks.get_task(self.home, pending["task_id"])["status"], "failed")
            self.assertEqual(tasks.get_task(self.home, first["task_id"])["status"], "completed")
            executor.assert_not_called()
            retried = tasks.retry(self.home, queued["task_id"])
            self.assertNotEqual(retried["attempt_id"], queued["attempt_id"])

    def test_expired_attempt_cannot_finish(self):
        from personal_ai_hub import tasks

        with closing(tasks._open_db(self.home)) as db, db:
            for key, expiry in (("lost", 20), ("alive", 40)):
                db.execute("""INSERT INTO routed_tasks(task_id,status,question,created_at,updated_at,attempt_id)
                              VALUES(?,'running','q','','',?)""", (key, key))
                db.execute("INSERT INTO task_attempts VALUES(?,?,'worker',10,?,'running')", (key, key, expiry))
        with patch.object(tasks.time, "time", return_value=20):
            self.assertEqual(tasks.get_task(self.home, "lost")["status"], "unknown")
            self.assertEqual(tasks.get_task(self.home, "alive")["status"], "running")
            with closing(tasks._open_db(self.home)) as db, db:
                db.execute("UPDATE routed_tasks SET attempt_id='next', status='running' WHERE task_id='lost'")
                self.assertFalse(tasks._finish_attempt(db, "lost", "completed"))

    def test_snapshot_pages_and_stale_cursor(self):
        roots = seed(self.root)
        with patch.object(episodes, "discover_default_log_roots", return_value=roots) as discover:
            page = episodes.search_page(self.home, "baseline", limit=2)
            token = page["next_cursor"]
            hits = page["matches"]
            while page["next_cursor"]:
                page = episodes.search_page(self.home, "baseline", limit=2, cursor=page["next_cursor"])
                hits.extend(page["matches"])
            self.assertEqual(len({(h["session_id"], h["turn_index"]) for h in hits}), 5)
            self.assertEqual(discover.call_count, 1)
            for cursor, query in ((token + "0", "baseline"), (token, "other")):
                with self.assertRaises(ValueError):
                    episodes.search_page(self.home, query, cursor=cursor)
            write_log(roots["claude"] / "new.jsonl", {"type": "user", "message": {"content": "newdata"}})
            self.assertEqual(len(episodes.search_page(self.home, "newdata", fresh=True)["matches"]), 1)
            with self.assertRaises(ValueError):
                episodes.search_page(self.home, "baseline", cursor=token)

    def test_search_scope_and_grouping(self):
        from personal_ai_hub import auth_policy

        roots = seed(self.root)
        project = self.root / "demo"
        project.mkdir()
        auth_policy.register_project_source(self.home, "demo", str(project))
        for name, cwd, count in (("one", project, 10), ("two", project / "sub", 1),
                                 ("other", self.root / "demo2", 1), ("unknown", "", 1)):
            row = {"type": "user", "timestamp": stamp(3), "cwd": str(cwd), "message": {"content": "测试"}}
            write_log(roots["claude"] / f"{name}.jsonl", *([row] * count))
        measure_sync(self.home, roots)
        options = dict(project="demo", sources=["claude", "codex"], role="user",
                       group_by="session", limit=2, since="2026-01-01T08:00:03+08:00")
        hits = episodes.search_sessions(self.home, "测试", **options)
        self.assertEqual([(m["session_id"], m["hit_count"]) for m in hits], [("claude:one", 10), ("claude:two", 1)])
        self.assertEqual(len(episodes.search_sessions(self.home, "测试", exclude_session_id="claude:one", **options)), 1)
        self.assertFalse(episodes.search_sessions(self.home, "测试", until=stamp(3), **options))
        with self.assertRaises(ValueError):
            episodes.search_sessions(self.home, "测试", source="agy", **options)

    def test_resume_partial_and_rewrite(self):
        roots = seed(self.root)
        measure_sync(self.home, roots)
        for kind, path, row in (
            ("claude", roots["claude"] / "b3.jsonl", {"type": "assistant", "message": {"content": "中文"}}),
            ("codex", roots["codex"] / "rollout.jsonl", {"type": "response_item", "payload": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "中文"}]}}),
        ):
            old = path.read_bytes()
            data = json.dumps(row, ensure_ascii=False).encode() + b"\n"
            split = data.index("中".encode()) + 1
            before = snapshot(self.home)
            with path.open("ab") as stream:
                stream.write(data[:split])
            self.assertEqual(measure_sync(self.home, roots)["turn_inserts"], 0)
            self.assertEqual(snapshot(self.home), before)
            with path.open("ab") as stream:
                stream.write(data[split:])
            self.assertEqual(measure_sync(self.home, roots)["turn_inserts"], 1)
            appended = snapshot(self.home)
            measure_sync(self.home, roots, force=True)
            self.assertEqual(snapshot(self.home), appended)
            path.write_bytes(old.replace(b"baseline", b"modified") + data + data)
            self.assertEqual(measure_sync(self.home, roots)["turn_inserts"], 3)
            self.assertTrue(episodes.search_sessions(self.home, "modified", source=kind))

    def test_legacy_upgrade_retry_and_restore(self):
        self.home.mkdir()
        path = self.home / "episodes.sqlite3"
        backup = self.root / "backup.sqlite3"
        with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(backup)) as dest:
            db.executescript("""
                CREATE TABLE episode_sources(file_path TEXT PRIMARY KEY, kind TEXT, session_id TEXT UNIQUE,
                    cwd TEXT, first_ts TEXT, last_ts TEXT, mtime_ns INTEGER, size INTEGER, turn_count INTEGER,
                    parse_errors INTEGER, skipped_subagent INTEGER, consolidated_turns INTEGER,
                    status TEXT, last_consolidated_at TEXT);
                CREATE TABLE turns(id TEXT PRIMARY KEY, session_id TEXT, kind TEXT, turn_index INTEGER,
                    role TEXT, content TEXT, ts TEXT);
                INSERT INTO episode_sources VALUES('old','claude','s','','','',1,1,1,0,0,1,'done','');
                INSERT INTO turns VALUES('s:0','s','claude',0,'user','保留原文','');
            """)
            db.backup(dest)
        with patch.object(episodes, "EPISODES_SCHEMA", episodes.EPISODES_SCHEMA + "\nINVALID SQL;"):
            with self.assertRaises(sqlite3.OperationalError):
                episodes.open_episodes_db(self.home)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='turns_fts'").fetchone())
        for attempt in range(3):
            if attempt == 2:
                with closing(sqlite3.connect(backup)) as src, closing(sqlite3.connect(path)) as dest:
                    src.backup(dest)
            with closing(episodes.open_episodes_db(self.home)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], episodes.SCHEMA_VERSION)
                self.assertEqual(tuple(db.execute("SELECT content, raw_chars FROM turns").fetchone()), ("保留原文", 4))
                self.assertEqual(tuple(db.execute(
                    "SELECT consolidated_turns, parser_version, agy_pair_stamp FROM episode_sources"
                ).fetchone()), (1, 1, ""))
