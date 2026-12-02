import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from personal_ai_hub import store

ROOT = Path(__file__).resolve().parents[1]


class HubTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "hub data"
        store.initialize(self.home)
        self.private = store.add_private(
            self.home, "rag-demo", "PRIVATE-ONLY-4591", "排障 PRIVATE-ONLY-4591", "PRIVATE-SOURCE")
        self.shared = store.add_private(
            self.home, "rag-demo", "混合检索", "先排障，再用 BM25 和 RRF 查检查点", "PRIVATE-PATH")
        self.other = store.add_private(self.home, "other", "排障", "排障 BM25 OTHER-ONLY")
        store.publish(self.home, self.shared, source_alias="虚构文档")
        store.publish(self.home, self.other)

    def test_boundary_and_language(self):
        for query in ["排障", "BM25", "检查点", 'BM25" OR "排障', "排障？"]:
            result = store.search_shared(self.home, "rag-demo", query)
            self.assertEqual([r["id"] for r in result], [self.shared])
            self.assertNotIn("PRIVATE", str(result))
            self.assertNotIn("OTHER-ONLY", str(result))
        self.assertEqual(store.search_shared(self.home, "rag-demo", "PRIVATE-ONLY-4591"), [])
        self.assertEqual(store.search_shared(self.home, "unknown", "排障"), [])

    def test_revoke_and_limits(self):
        big = store.add_private(self.home, "rag-demo", "边界", "界" * 1000)
        store.publish(self.home, big)
        record = store.search_shared(self.home, "rag-demo", "边界")[0]
        self.assertEqual(len(record["excerpt"]), 320)
        self.assertTrue(record["truncated"])
        self.assertNotIn("body", record)
        for invalid in (0, 9, True):
            with self.assertRaises(ValueError):
                store.search_shared(self.home, "rag-demo", "边界", invalid)
        store.delete_note(self.home, "shared", self.shared)
        self.assertEqual(store.search_shared(self.home, "rag-demo", "BM25"), [])
        self.assertEqual(store.get_note(self.home, "private", self.shared)["id"], self.shared)

    def test_proposals(self):
        pid = store.propose(self.home, "rag-demo", "claude-code", "期望", "新事实")
        self.assertEqual(store.search_shared(self.home, "rag-demo", "新事实"), [])
        store.review(self.home, pid, accept=True)
        self.assertEqual(store.proposals(self.home), [])
        self.assertEqual(store.get_note(self.home, "private", pid)["source"], "proposal:claude-code")
        self.assertEqual(store.search_shared(self.home, "rag-demo", "新事实"), [])
        store.publish(self.home, pid)
        self.assertEqual(store.search_shared(self.home, "rag-demo", "新事实")[0]["id"], pid)
        pid = store.propose(self.home, "rag-demo", "claude-code", "不用", "不要接受")
        store.review(self.home, pid)
        with self.assertRaises(ValueError):
            store.get_note(self.home, "private", pid)

    def cli(self, *args):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        result = subprocess.run([sys.executable, "-m", "personal_ai_hub",
                                 "--home", str(self.home), *args],
                                cwd=self.home, env=env, check=True, capture_output=True)
        return json.loads(result.stdout)

    def test_cli_preview_and_export(self):
        p = self.home / "new.txt"
        p.write_text("虚构的新笔记", encoding="utf-8")
        r = self.cli("add", "rag-demo", "命令行", "--body-file", str(p), "--source", "LOCAL-PATH")
        self.assertEqual(self.cli("publish", r["id"])["status"], "preview")
        self.assertEqual(store.search_shared(self.home, "rag-demo", "命令行"), [])
        self.cli("publish", r["id"], "--confirm")
        export = self.home / "export.json"
        self.cli("export", str(export))
        data = json.loads(export.read_text(encoding="utf-8"))
        self.assertEqual(data["format"], 1)
        self.assertNotIn("private", data)
        self.assertNotIn("LOCAL-PATH", str(data))
        self.assertNotIn("PRIVATE-ONLY", str(data))

    def test_cli_edit_and_republish_preserve_boundary(self):
        note = self.shared
        self.assertEqual(self.cli("publish", note, "--confirm")["status"], "already_shared")
        self.assertEqual(self.cli("publish", note, "--source-alias", "新来源", "--confirm")["status"], "updated")
        p = self.home / "replacement.txt"
        p.write_text("新正文讲 reranking，不再含旧关键字。", encoding="utf-8-sig")
        self.assertEqual(self.cli("edit", note, "--title", "新的索引",
                                  "--body-file", str(p), "--source", "STILL-PRIVATE")["status"], "private_updated")
        self.assertEqual(store.search_shared(self.home, "rag-demo", "reranking"), [])
        self.assertEqual(store.search_shared(self.home, "rag-demo", "BM25")[0]["id"], note)
        preview = self.cli("publish", note)["note"]
        self.assertEqual(preview["source"], "新来源")
        self.assertNotIn("STILL-PRIVATE", str(preview))
        self.assertEqual(self.cli("publish", note, "--confirm")["status"], "updated")
        hit = store.search_shared(self.home, "rag-demo", "reranking")[0]
        self.assertEqual(hit["id"], note)
        self.assertEqual(hit["source"], "新来源")
        self.assertEqual(store.search_shared(self.home, "rag-demo", "BM25"), [])
        self.assertEqual(self.cli("publish", note, "--source-alias", "", "--confirm")["status"], "updated")
        self.assertEqual(store.get_note(self.home, "shared", note)["source"], "")

    def test_excerpts_cover_tail_hits_and_rank_more_terms_first(self):
        old = store.add_private(self.home, "rag-demo", "多词", "填充" * 300 + "Milvus 可以做 hybrid 检索和排障。")
        recent = store.add_private(self.home, "rag-demo", "单词", "只使用 Milvus。")
        store.publish(self.home, old)
        store.publish(self.home, recent)
        matches = store.search_shared(self.home, "rag-demo", "MILVUS hybrid")
        self.assertEqual([m["id"] for m in matches], [old, recent])
        for query, key in [("MILVUS hybrid", "hybrid"), ("检索", "检索"), ("排障。", "排障")]:
            hit = next(m for m in store.search_shared(self.home, "rag-demo", query) if m["id"] == old)
            self.assertIn(key, hit["excerpt"])
            self.assertEqual(len(hit["excerpt"]), 320)
            self.assertTrue(hit["truncated"])

    def test_reinitialize_upgrades_existing_fts_trigger(self):
        with store.connect(self.home, "shared", migrating=True) as db:
            db.execute("DROP TRIGGER notes_update")
            db.execute("PRAGMA journal_mode=DELETE")
        store.update_private(self.home, self.shared, body="新的 temporal 索引")
        with self.assertRaisesRegex(RuntimeError, "run init"):
            store.publish(self.home, self.shared)
        store.initialize(self.home)
        store.initialize(self.home)
        self.assertEqual(store.search_shared(self.home, "rag-demo", "BM25")[0]["id"], self.shared)
        self.assertEqual(store.publish(self.home, self.shared), "updated")
        self.assertEqual(store.search_shared(self.home, "rag-demo", "BM25"), [])
        self.assertEqual(store.search_shared(self.home, "rag-demo", "temporal")[0]["id"], self.shared)

    def test_journal_compatibility_and_busy_timeout(self):
        for version, expected in [((3, 44, 5), False), ((3, 44, 6), True),
                                  ((3, 50, 7), True), ((3, 51, 2), False), ((3, 51, 3), True)]:
            self.assertEqual(store.supports_safe_wal(version), expected)
        # Test the conservative branch without requiring an older Python runtime.
        with patch.object(store.sqlite3, "sqlite_version_info", (3, 51, 2)):
            store.initialize(self.home)
            with store.connect(self.home, "shared", readonly=True) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)

    @unittest.skipUnless(store.supports_safe_wal(store.sqlite3.sqlite_version_info), "patched SQLite required")
    def test_wal_allows_publish_during_read_snapshot(self):
        new = store.add_private(self.home, "rag-demo", "并发", "新增共享资料")
        with store.connect(self.home, "shared", readonly=True) as reader:
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            reader.execute("BEGIN")
            self.assertIsNone(reader.execute("SELECT id FROM notes WHERE id=?", (new,)).fetchone())
            self.assertEqual(store.publish(self.home, new), "shared")
            self.assertIsNone(reader.execute("SELECT id FROM notes WHERE id=?", (new,)).fetchone())
        self.assertEqual(store.search_shared(self.home, "rag-demo", "新增共享资料")[0]["id"], new)

    def test_live_two_stdio_clients(self):
        async def client_run(name, writable=False):
            args = ["-m", "personal_ai_hub", "--home", str(self.home),
                    "serve", "--project", "rag-demo", "--client", name]
            if writable:
                args.append("--allow-proposals")
            params = StdioServerParameters(command=sys.executable, args=args, cwd=str(ROOT))
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    self.assertEqual(set(tools), {"search_context", "propose_memory"} if writable
                                     else {"search_context"})
                    fields = tools["search_context"].inputSchema["properties"]
                    self.assertNotIn("project", fields)
                    self.assertEqual((fields["limit"]["minimum"], fields["limit"]["maximum"]), (1, 5))
                    self.assertEqual(fields["query"]["maxLength"], 180)
                    for query in ("PRIVATE-ONLY-4591", "OTHER-ONLY"):
                        denied = await session.call_tool("search_context", {"query": query})
                        self.assertFalse(denied.isError)
                        self.assertEqual(denied.structuredContent["matches"], [])
                    result = await session.call_tool("search_context", {"query": "排障"})
                    self.assertFalse(result.isError)
                    self.assertNotIn("PRIVATE", str(result))
                    if writable:
                        props = tools["propose_memory"].inputSchema["properties"]
                        self.assertEqual(props["body"]["maxLength"], 1500)
                        suggestion = await session.call_tool(
                            "propose_memory", {"title": "待确认", "body": "MCP-PENDING"})
                        self.assertFalse(suggestion.isError)
                        denied = await session.call_tool("search_context", {"query": "MCP-PENDING"})
                        self.assertEqual(denied.structuredContent["matches"], [])
                    return result.structuredContent["matches"]

        async def run():
            first = await client_run("codex-test")
            second = await client_run("claude-test", True)
            self.assertEqual(first, second)
            self.assertEqual(first[0]["id"], self.shared)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
