import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from personal_ai_hub import auth_policy, cli, episodes, executors, obsidian_index, reminders, router, store, tasks

ROOT = Path(__file__).resolve().parents[1]


class RouterAndObsidianTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pah-router-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "hub"
        store.initialize(self.home)
        self.obsidian = self.root / "MyObsidian"
        self.obsidian.mkdir()
        (self.obsidian / ".obsidian").mkdir()
        (self.obsidian / ".obsidian" / "workspace.md").write_text("SECRET-INTERNAL", encoding="utf-8")
        (self.obsidian / "架构笔记.md").write_text(
            "我们的订单服务采用幂等键 + Outbox 模式，数据库是 PostgreSQL。",
            encoding="utf-8",
        )
        self.project_dir = self.root / "my-app"
        self.project_dir.mkdir()
        (self.project_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")

    def test_obsidian_incremental_index_and_chinese_search(self):
        stats1 = obsidian_index.sync_obsidian_index(self.home, [str(self.obsidian)])
        self.assertEqual(stats1, {"indexed": 1, "chunks": 1, "updated": 1, "removed": 0, "skipped_private": 0})
        # Second sync with no changes should not re-read files
        stats2 = obsidian_index.sync_obsidian_index(self.home, [str(self.obsidian)])
        self.assertEqual(stats2, {"indexed": 1, "chunks": 1, "updated": 0, "removed": 0, "skipped_private": 0})

        # 2-char Chinese search + 3+ char FTS5 search
        hits_cn = obsidian_index.search_obsidian(self.home, [str(self.obsidian)], "幂等")
        self.assertEqual(len(hits_cn), 1)
        self.assertEqual(hits_cn[0]["rel_path"], "架构笔记.md")
        self.assertIn("Outbox", hits_cn[0]["excerpt"])

        hits_en = obsidian_index.search_obsidian(self.home, [str(self.obsidian)], "PostgreSQL")
        self.assertEqual(len(hits_en), 1)
        # Hidden .obsidian folder is ignored
        self.assertEqual(obsidian_index.search_obsidian(self.home, [str(self.obsidian)], "SECRET-INTERNAL"), [])

        # Delete file removes it from index
        (self.obsidian / "架构笔记.md").unlink()
        stats3 = obsidian_index.sync_obsidian_index(self.home, [str(self.obsidian)])
        self.assertEqual(stats3, {"indexed": 0, "chunks": 0, "updated": 0, "removed": 1, "skipped_private": 0})

    def test_explicit_override_and_dry_run_with_obsidian_context(self):
        auth_policy.add_obsidian_dir(self.home, str(self.obsidian))
        auth_policy.register_project_source(self.home, "my-app", str(self.project_dir), note="订单后端服务")
        # Private note must never be leaked by router context gathering
        store.add_private(self.home, "my-app", "绝密", "PRIVATE-DO-NOT-LEAK 幂等")

        res = router.ask(self.home, "@claude 排查订单幂等逻辑", project="my-app", dry_run=True)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["route"]["agent"], "claude-code")
        self.assertEqual(res["route"]["mode"], "repo_read")
        self.assertEqual(res["context"]["obsidian_hits"], 1)
        self.assertIn("Outbox", res["context_preview"])
        self.assertNotIn("PRIVATE-DO-NOT-LEAK", res["context_preview"])

    def test_deepseek_router_and_answer_round_trip(self):
        auth_policy.configure_router_settings(
            self.home, enabled=True, provider="deepseek", api_key="ds-test-key"
        )
        auth_policy.configure_provider_settings(self.home, deepseek_api_key="ds-test-key")
        auth_policy.add_obsidian_dir(self.home, str(self.obsidian))

        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            calls.append(body)
            if len(calls) == 1:
                # Router call
                route_json = {
                    "agent": "deepseek",
                    "project": None,
                    "need_obsidian": True,
                    "context_query": "幂等",
                    "mode": "chat",
                    "reason": "知识库问答，直接走 DeepSeek 最快",
                }
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(route_json)}}]})
            # Execution call
            return httpx.Response(200, json={"choices": [{"message": {"content": "采用幂等键 + Outbox 模式。"}}]})

        transport = httpx.MockTransport(handler)
        res = router.ask(self.home, "我们订单服务怎么保证幂等？", transport=transport)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["route"]["agent"], "deepseek")
        self.assertFalse(res["route"]["fallback"])
        self.assertEqual(res["context"]["obsidian_hits"], 1)
        self.assertIn("Outbox", res["answer"])
        self.assertEqual(len(calls), 2)
        self.assertIn("Outbox", calls[1]["messages"][1]["content"])

    def test_router_fail_closed_fallback_on_error(self):
        auth_policy.configure_router_settings(
            self.home, enabled=True, provider="deepseek", api_key="ds-test-key", fallback_agent="openai"
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(500, text="upstream error"))
        decision = router.decide_route(self.home, "帮我改一下代码", transport=transport)
        self.assertTrue(decision["fallback"])
        self.assertEqual(decision["agent"], "openai")
        self.assertEqual(decision["mode"], "chat")

    def test_claude_executor_follows_cc_switch_with_path_relay(self):
        fake_cc = {
            "ANTHROPIC_BASE_URL": "https://relay.example.com/v1/anthropic",
            "ANTHROPIC_AUTH_TOKEN": "tok-chatgpt-relay",
            "ANTHROPIC_MODEL": "gpt-5",
        }
        captured: dict = {}

        def fake_run_cli(argv, prompt, *, cwd, env, timeout_sec):
            captured["argv"] = argv
            captured["cwd"] = cwd
            captured["env"] = env
            return "claude-reply"

        with (
            patch.object(auth_policy, "read_cc_switch_claude_settings", return_value=fake_cc),
            patch.object(executors, "_resolve_binary", return_value=r"C:\fake\claude.exe"),
            patch.object(executors, "_run_cli", side_effect=fake_run_cli),
        ):
            out = executors.run_claude_code("explain main.py", cwd=str(self.project_dir), follow_cc_switch=True)
        self.assertEqual(out, "claude-reply")
        self.assertEqual(captured["env"]["ANTHROPIC_BASE_URL"], "https://relay.example.com/v1/anthropic")
        self.assertEqual(captured["env"]["ANTHROPIC_AUTH_TOKEN"], "tok-chatgpt-relay")
        self.assertIn("--model", captured["argv"])
        self.assertIn("gpt-5", captured["argv"])

    def test_antigravity_executor_invokes_sandboxed_plan_mode(self):
        captured: dict = {}

        def fake_run_cli(argv, prompt, *, cwd, env, timeout_sec):
            captured["argv"] = argv
            captured["cwd"] = cwd
            return "agy-plan-reply"

        with (
            patch.object(executors, "_resolve_binary", return_value=r"C:\fake\agy.exe"),
            patch.object(executors, "_run_cli", side_effect=fake_run_cli),
        ):
            out = executors.run_antigravity("design architecture", cwd=str(self.project_dir))
        self.assertEqual(out, "agy-plan-reply")
        self.assertTrue(any(arg.startswith("--print=") for arg in captured["argv"]))
        self.assertIn("--mode", captured["argv"])
        self.assertIn("plan", captured["argv"])
        self.assertIn("--sandbox", captured["argv"])

    def test_codex_executor_reads_output_last_message_file(self):
        captured: dict = {}

        def fake_run_cli(argv, prompt, *, cwd, env, timeout_sec):
            captured["argv"] = argv
            captured["cwd"] = cwd
            out_idx = argv.index("-o") + 1
            Path(argv[out_idx]).write_text("codex-clean-answer", encoding="utf-8")
            return "noisy stdout"

        with (
            patch.object(executors, "_resolve_binary", return_value=r"C:\fake\codex.exe"),
            patch.object(executors, "_run_cli", side_effect=fake_run_cli),
        ):
            out = executors.run_codex("review main.py", cwd=str(self.project_dir))
        self.assertEqual(out, "codex-clean-answer")
        self.assertIn("exec", captured["argv"])
        self.assertIn("--sandbox", captured["argv"])
        self.assertIn("read-only", captured["argv"])
        self.assertEqual(captured["argv"][-1], "-")

        dry = router.ask(self.home, "@codex review main.py", dry_run=True)
        self.assertEqual(dry["route"]["agent"], "codex")

    def test_cli_config_masks_keys_and_ask_dry_run(self):
        def run_cli(*args):
            raw_buf = io.BytesIO()
            wrapper = io.TextIOWrapper(raw_buf, encoding="utf-8")
            with redirect_stdout(wrapper):
                rc = cli.main(["--home", str(self.home), *args])
            wrapper.flush()
            self.assertEqual(rc, 0)
            return json.loads(raw_buf.getvalue().decode("utf-8"))

        run_cli("config", "router", "--enable", "--provider", "deepseek", "--api-key", "sk-secret-ds")
        run_cli("config", "provider", "--deepseek-key", "sk-secret-ds", "--openai-key", "sk-secret-oai")
        obs = run_cli("config", "add-obsidian", str(self.obsidian))
        self.assertEqual(obs["sync"]["indexed"], 1)
        run_cli("config", "add-project", "my-app", str(self.project_dir), "--note", "测试项目")

        shown = run_cli("config", "show")
        self.assertEqual(shown["router"]["api_key"], "***")
        self.assertEqual(shown["providers"]["deepseek_api_key"], "***")
        self.assertEqual(shown["providers"]["openai_api_key"], "***")
        self.assertEqual(shown["router"]["provider"], "deepseek")

        dry = run_cli("ask", "@agy", "帮我规划下订单系统重构", "--project", "my-app", "--dry-run")
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["route"]["agent"], "antigravity")

    def test_notion_queries_route_to_codex_or_antigravity_without_hub_notion_fetch(self):
        msgs = router._build_router_messages(
            "帮我搜一下 Notion 里的 eSIM 记录",
            {},
            has_obsidian=False,
            forced_project=None,
        )
        system_prompt = msgs[0]["content"]
        self.assertIn("codex", system_prompt)
        self.assertIn("antigravity", system_prompt)
        self.assertIn("Notion", system_prompt)
        self.assertNotIn("need_notion", router.ROUTER_JSON_SCHEMA["properties"])

        res = router.ask(
            self.home,
            "帮我查一下 Notion 里的 Q4 路线图",
            dry_run=True,
        )
        self.assertEqual(res["route"]["agent"], "codex")
        self.assertFalse(res["route"]["fallback"])
        self.assertFalse(res["route"]["need_obsidian"])
        self.assertFalse(res["route"]["need_memory"])
        self.assertNotIn("notion_hits", res["context"])
        self.assertNotIn("need_notion", res["route"])

    def test_stdio_project_handoff_and_recovery(self):
        from personal_ai_hub import lifecycle

        auth_policy.register_project_source(self.home, "my-app", str(self.project_dir))
        logs = self.root / "logs"
        logs.mkdir()
        for name, cwd in (("original", self.project_dir), ("other", self.obsidian)):
            entries = [{"type": "session_meta", "payload": {"id": name, "cwd": str(cwd)}}]
            for role, text in (("user", "continue-work"), ("assistant", "progress-" + name)):
                entries.append({"type": "response_item", "timestamp": "2026-01-01T00:00:00Z",
                                "payload": {"type": "message", "role": role,
                                            "content": [{"type": "input_text", "text": text}]}})
            (logs / (name + ".jsonl")).write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        current = self.root / "claude"
        current.mkdir()
        (current / "now.jsonl").write_text(json.dumps({"type": "user", "cwd": str(self.project_dir),
            "timestamp": "2026-01-01T12:00:00Z", "message": {"content": "continue-work"}}) + "\n", encoding="utf-8")
        roots = {"codex": logs, "claude": current}
        episodes.sync_episodes(self.home, roots=roots)

        async def exercise():
            params = StdioServerParameters(command=sys.executable, cwd=str(ROOT),
                args=["-m", "personal_ai_hub", "--home", str(self.home), "serve-assistant"])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                args = {"project": "my-app", "query": "continue-work", "since": "2026-01-01", "until": "2026-01-02"}
                multiple = await session.call_tool("prepare_handoff", args)
                self.assertEqual(multiple.structuredContent["status"], "needs_selection")
                args["exclude_session_id"] = "claude:now"
                handoff = await session.call_tool("prepare_handoff", args)
                self.assertEqual(handoff.structuredContent["status"], "ready")
                self.assertIn("progress-original", str(handoff.structuredContent))
                self.assertNotIn("progress-other", str(handoff.structuredContent))
                (logs / "original.jsonl").unlink()
                episodes.sync_episodes(self.home, roots=roots)
                self.assertEqual((await session.call_tool("prepare_handoff", args)).structuredContent["status"],
                                 "not_found")
                lifecycle.manage(self.home, "restore", lifecycle.marker("codex:original"), confirm=True)
                episodes.sync_episodes(self.home, roots=roots)
                self.assertEqual((await session.call_tool("prepare_handoff", args)).structuredContent["status"], "ready")

        asyncio.run(exercise())

    def test_live_assistant_stdio_mcp_server(self):
        (self.obsidian / "脱敏测试.md").write_text(
            "排查网关令牌 sk-1234567890abcdef1234567890abcdef 泄露。\n",
            encoding="utf-8",
        )
        auth_policy.add_obsidian_dir(self.home, str(self.obsidian))
        auth_policy.register_project_source(self.home, "my-app", str(self.project_dir), note="订单服务")

        async def run_client():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "personal_ai_hub", "--home", str(self.home), "serve-assistant"],
                cwd=str(ROOT),
            )
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = {t.name for t in (await session.list_tools()).tools}
                    self.assertEqual(
                        tools,
                        {
                            "search_obsidian",
                            "list_sources",
                            "ask_agent",
                            "get_task_result",
                            "get_core_memory",
                            "get_recent_sessions",
                            "search_memory",
                            "search_sessions",
                            "get_session_turns",
                            "prepare_handoff",
                        },
                    )
                    self.assertNotIn("search_notion", tools)

                    src = await session.call_tool("list_sources", {})
                    self.assertFalse(src.isError)
                    self.assertEqual(src.structuredContent["obsidian_dir_count"], 1)
                    self.assertEqual(src.structuredContent["projects"][0]["project"], "my-app")

                    obs = await session.call_tool("search_obsidian", {"query": "幂等"})
                    self.assertFalse(obs.isError)
                    self.assertEqual(len(obs.structuredContent["matches"]), 1)

                    redacted = await session.call_tool("search_obsidian", {"query": "网关令牌"})
                    self.assertFalse(redacted.isError)
                    self.assertEqual(len(redacted.structuredContent["matches"]), 1)
                    self.assertNotIn("sk-1234567890abcdef", redacted.structuredContent["matches"][0]["excerpt"])

                    dry = await session.call_tool(
                        "ask_agent",
                        {"question": "@agy 规划订单幂等方案", "project": "my-app", "dry_run": True},
                    )
                    self.assertFalse(dry.isError)
                    self.assertEqual(dry.structuredContent["route"]["agent"], "antigravity")

        asyncio.run(run_client())

    def test_obsidian_heading_chunks_past_64kb_and_frontmatter_private_skip(self):
        big_prefix = ("这是一段用于填充超过64KB的普通技术笔记内容。\n\n" * 1600)
        self.assertGreater(len(big_prefix.encode("utf-8")), 65536)
        (self.obsidian / "长文档.md").write_text(
            f"# 开头\n{big_prefix}\n## 尾部配置\n德国沃达丰 CallYa 保号记录在文档最尾部。\n",
            encoding="utf-8",
        )
        (self.obsidian / "敏感日记.md").write_text(
            "---\nprivate: true\n---\n银行卡密码和私人账户记录不应被索引。\n",
            encoding="utf-8",
        )
        (self.obsidian / "隐藏笔记.md").write_text(
            "---\nagent_access: hidden\n---\n隐藏项目代号 AlphaSecret。\n",
            encoding="utf-8",
        )

        stats = obsidian_index.sync_obsidian_index(self.home, [str(self.obsidian)])
        self.assertGreaterEqual(stats["skipped_private"], 2)

        tail_hits = obsidian_index.search_obsidian(self.home, [str(self.obsidian)], "CallYa", auto_sync=False)
        self.assertEqual(len(tail_hits), 1)
        self.assertEqual(tail_hits[0]["title"], "长文档")
        self.assertEqual(tail_hits[0]["heading"], "尾部配置")

        priv_hits = obsidian_index.search_obsidian(self.home, [str(self.obsidian)], "银行卡密码", auto_sync=False)
        self.assertEqual(priv_hits, [])
        hidden_hits = obsidian_index.search_obsidian(self.home, [str(self.obsidian)], "AlphaSecret", auto_sync=False)
        self.assertEqual(hidden_hits, [])

    def test_legacy_config_with_notion_key_loads_cleanly(self):
        (self.home / "config.toml").write_text(
            '[sources]\nobsidian_dirs = []\nnotion_api_key = "ntn_legacy_key"\n',
            encoding="utf-8",
        )
        cfg = auth_policy.load_runtime_config(self.home, include_env=False)
        self.assertEqual(cfg.sources.obsidian_dirs, [])

    def test_proactive_due_date_reminders_scan_push_and_dedup(self):
        import datetime as dt

        auth_policy.add_obsidian_dir(self.home, str(self.obsidian))
        auth_policy.configure_telegram_settings(self.home, enabled=True, bot_token="123456:TEST_TOKEN")
        pair = auth_policy.open_telegram_pair_window(self.home)
        self.assertTrue(auth_policy.consume_telegram_pair_code(self.home, 998877, pair["code"]))

        (self.obsidian / "保号清单.md").write_text(
            "\n".join(
                [
                    "- [ ] 德国沃达丰保号到期 2026-12-03",
                    "- [x] 已完成续费 2026-12-02",
                    "~~旧卡保号 2026-12-02~~",
                    "- 域名续费 📅 2026-12-05",
                    "- 明年到期 2027-06-01",
                ]
            ),
            encoding="utf-8",
        )
        (self.obsidian / "私密到期.md").write_text(
            "---\nprivate: true\n---\n私密账单到期 2026-12-02\n",
            encoding="utf-8",
        )

        sent_payloads: list[dict] = []

        def tg_handler(request: httpx.Request) -> httpx.Response:
            sent_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

        transport = httpx.MockTransport(tg_handler)
        today = dt.date(2026, 12, 1)

        first = reminders.check_and_notify(self.home, today=today, lead_days=7, transport=transport)
        self.assertEqual(first["due_count"], 2)
        self.assertEqual(first["pending_count"], 2)
        self.assertEqual(first["sent_to"], [998877])
        self.assertEqual(len(sent_payloads), 1)
        self.assertIn("德国沃达丰保号到期", sent_payloads[0]["text"])
        self.assertIn("域名续费", sent_payloads[0]["text"])
        self.assertNotIn("私密账单", sent_payloads[0]["text"])

        second = reminders.check_and_notify(self.home, today=today, lead_days=7, transport=transport)
        self.assertEqual(second["pending_count"], 0)
        self.assertEqual(len(sent_payloads), 1)

        cleared = reminders.reset_sent(self.home)
        self.assertEqual(cleared, 2)

    def test_routed_ask_flows_back_into_episodes_for_cross_client_search(self):
        auth_policy.configure_provider_settings(self.home, deepseek_api_key="sk-ds-test")

        def ds_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "劳动法经济补偿按 N+1 计算，令牌 sk-1234567890abcdef1234567890abcdef 应脱敏。"
                            }
                        }
                    ]
                },
            )

        res = router.ask(
            self.home,
            "@deepseek 离职赔偿怎么算",
            transport=httpx.MockTransport(ds_handler),
        )
        self.assertEqual(res["status"], "completed")
        self.assertTrue(res.get("episode_session_id", "").startswith("hub:"))

        found = episodes.search_sessions(self.home, "经济补偿", limit=3, auto_sync=False)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["source"], "hub")
        self.assertNotIn("sk-1234567890abcdef", found[0]["excerpt"])

    def test_need_memory_false_skips_memory_and_sensitive_policy_enforces_allowlist_and_redaction(self):
        auth_policy.add_obsidian_dir(self.home, str(self.obsidian))
        (self.obsidian / "劳动法笔记.md").write_text(
            "劳动法仲裁要点，内部测试密钥 sk-9999999999abcdef9999999999abcdef。\n",
            encoding="utf-8",
        )
        auth_policy.configure_router_settings(
            self.home,
            enabled=True,
            provider="deepseek",
            api_key="sk-router-key",
            strict_privacy=False,
            sensitive_allowed_agents=["codex", "antigravity"],
        )

        # Create a resident USER.md memory so we can verify need_memory=False omits <ai_memory>.
        mem_dir = self.home / "_ai_memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        (mem_dir / "USER.md").write_text("# User\n偏好精简回答。\n", encoding="utf-8")

        def route_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "agent": "deepseek",
                                        "project": None,
                                        "need_obsidian": True,
                                        "need_memory": False,
                                        "context_query": "劳动法仲裁",
                                        "mode": "chat",
                                        "reason": "一般问答",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        dry = router.ask(
            self.home,
            "帮我整理劳动法仲裁的赔偿要点",
            dry_run=True,
            transport=httpx.MockTransport(route_handler),
        )
        # Sensitive-domain policy reroutes deepseek -> codex
        self.assertTrue(dry["route"]["sensitive"])
        self.assertEqual(dry["route"]["agent"], "codex")
        self.assertIn("敏感域策略限制", dry["route"]["reason"])
        # need_memory=False omits <ai_memory>
        self.assertNotIn("<ai_memory>", dry["context_preview"])
        # Sensitive topic forces redaction even when strict_privacy=False
        self.assertIn("劳动法仲裁要点", dry["context_preview"])
        self.assertNotIn("sk-9999999999abcdef", dry["context_preview"])

    def test_async_task_fast_return_background_transition_and_outbound_redaction(self):
        import time

        auth_policy.configure_provider_settings(self.home, deepseek_api_key="sk-ds-test")

        def fast_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "快速回答，密钥 sk-11112222333344445555666677778888 必须脱敏。"}}]},
            )

        fast_res = tasks.submit_routed_task(
            self.home,
            "@deepseek 快速测试",
            wait_sec=5.0,
            transport=httpx.MockTransport(fast_handler),
        )
        self.assertEqual(fast_res["status"], "completed")
        self.assertTrue(fast_res["task_id"].startswith("tsk_"))
        self.assertNotIn("sk-1111222233334444", fast_res["answer"])

        def slow_handler(request: httpx.Request) -> httpx.Response:
            time.sleep(0.25)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "慢任务完成，令牌 sk-aaaabbbbccccddddeeeeffff11112222 已拦截。"}}]},
            )

        slow_res = tasks.submit_routed_task(
            self.home,
            "@deepseek 慢任务测试",
            wait_sec=0.05,
            transport=httpx.MockTransport(slow_handler),
        )
        self.assertEqual(slow_res["status"], "running")
        tid = slow_res["task_id"]

        polled = None
        for _ in range(30):
            polled = tasks.get_task(self.home, tid)
            if polled["status"] != "running":
                break
            time.sleep(0.05)
        self.assertIsNotNone(polled)
        self.assertEqual(polled["status"], "completed")
        self.assertIn("慢任务完成", polled["answer"])
        self.assertNotIn("sk-aaaabbbbccccdddd", polled["answer"])
        self.assertTrue(polled.get("episode_session_id", "").startswith("hub:"))

    def test_execution_failover_respects_capabilities_and_sensitive_allowlist(self):
        auth_policy.configure_provider_settings(self.home, deepseek_api_key="sk-ds-test")

        # 1. Chat: deepseek 429 -> fails over to codex
        def ds_429(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, text="rate limit exceeded")

        with patch.object(executors, "run_codex", return_value="codex 兜底回答成功"):
            res = router.ask(
                self.home,
                "@deepseek 解释一下一致性哈希",
                transport=httpx.MockTransport(ds_429),
            )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["route"]["agent"], "codex")
        self.assertEqual(res["route"]["failover_from"][0]["agent"], "deepseek")
        self.assertEqual(res["answer"], "codex 兜底回答成功")

        # 2. Notion: codex fails -> fails over ONLY to antigravity
        with (
            patch.object(executors, "run_codex", side_effect=RuntimeError("codex quota exceeded")),
            patch.object(executors, "run_antigravity", return_value="agy Notion 查询成功") as agy_mock,
        ):
            res_n = router.ask(self.home, "查一下 Notion 里的保号记录")
        self.assertEqual(res_n["route"]["agent"], "antigravity")
        self.assertEqual(res_n["route"]["failover_from"][0]["agent"], "codex")
        self.assertEqual(agy_mock.call_count, 1)

        # 3. Sensitive allowlist strictly enforced: codex-only allowlist must NOT failover to antigravity
        auth_policy.configure_router_settings(self.home, sensitive_allowed_agents=["codex"])
        with (
            patch.object(executors, "run_codex", side_effect=RuntimeError("codex offline")),
            patch.object(executors, "run_antigravity", return_value="should not run") as agy_blocked,
        ):
            with self.assertRaises(RuntimeError):
                router.ask(self.home, "查一下 Notion 里的劳动法合同纠纷记录")
        self.assertEqual(agy_blocked.call_count, 0)


if __name__ == "__main__":
    unittest.main()
