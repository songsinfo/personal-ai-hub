import asyncio
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from personal_ai_hub import (
    auth_policy,
    briefing,
    daemon,
    privacy,
    repo_delegation,
    store,
    telegram_bot,
    vault_sync,
)

ROOT = Path(__file__).resolve().parents[1]


class V03SecurityAndAcceptanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "PersonalAIHub"
        store.initialize(self.home)

        # Seed project-a and project-b with private, shared, and inbox records
        self.priv_a = store.add_private(
            self.home, "project-a", "私人密钥备忘", "PRIVATE-A-SECRET", "C:/Users/alice/secret.txt"
        )
        self.shar_a = store.add_private(
            self.home,
            "project-a",
            "支付回调幂等设计",
            "订单服务使用唯一约束保障幂等，金额统一用整数分。",
            "C:/Users/alice/raw.md",
        )
        store.publish(self.home, self.shar_a, source_alias="架构文档")

        self.shar_b = store.add_private(
            self.home, "project-b", "B项目资料", "PROJECT-B-EXCLUSIVE-FACT", ""
        )
        store.publish(self.home, self.shar_b, source_alias="B文档")

    # -------- Priority 1: Project Scope, Origin Guard & Local-Only Inbox --------

    def test_scoped_tokens_project_isolation_and_inbox_only_writes(self):
        global_id = store.add_private(self.home, "global", "GLOBAL-VISIBILITY", "owner preference")
        store.publish(self.home, global_id)
        (self.home / "config.toml").write_text(
            '[server]\nallowed_extension_origins = ["chrome-extension://trustedextid"]\n',
            encoding="utf-8",
        )
        tok_a = auth_policy.issue_client_token(
            self.home, "chrome-a", ["project-a"], allow_proposals=True
        )["token"]
        tok_multi = auth_policy.issue_client_token(
            self.home, "chrome-multi", ["project-a", "project-b"], allow_proposals=False
        )["token"]

        with self.assertRaisesRegex(ValueError, "wildcard or 'all'"):
            auth_policy.issue_client_token(self.home, "bad", ["all"])

        app = daemon.create_app(self.home)

        async def run_checks():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as c:
                # 1. Evil web Origin is blocked even with a valid token
                evil = await c.get(
                    "/api/v1/projects",
                    headers={
                        "Authorization": f"Bearer {tok_a}",
                        "Origin": "https://evil.example.com",
                    },
                )
                self.assertEqual(evil.status_code, 403)

                # 2. Trusted extension Origin sees ONLY project-a
                ok_proj = await c.get(
                    "/api/v1/projects",
                    headers={
                        "Authorization": f"Bearer {tok_a}",
                        "Origin": "chrome-extension://trustedextid",
                    },
                )
                self.assertEqual(ok_proj.status_code, 200)
                self.assertEqual([p["slug"] for p in ok_proj.json()["projects"]], ["project-a"])

                # 3. Token scoped to project-a cannot read project-b or 'all'
                for forbidden in ("project-b", "all"):
                    res = await c.post(
                        "/api/v1/brief-pack",
                        headers={"Authorization": f"Bearer {tok_a}"},
                        json={"project": forbidden},
                    )
                    self.assertEqual(res.status_code, 403)

                # 4. Multi-project token MUST pass explicit project (no global active_project fallback)
                missing_proj = await c.post(
                    "/api/v1/brief-pack",
                    headers={"Authorization": f"Bearer {tok_multi}"},
                    json={},
                )
                self.assertEqual(missing_proj.status_code, 400)

                # 5. Archive (/api/v1/handoff) stays 100% local in inbox.sqlite3 and is invisible to search
                arch = await c.post(
                    "/api/v1/handoff",
                    headers={"Authorization": f"Bearer {tok_a}"},
                    json={
                        "project": "project-a",
                        "title": "网页结论",
                        "raw_text": "UNACCEPTED-WEB-CONCLUSION sk-1234567890abcdefghijklmnop",
                    },
                )
                self.assertEqual(arch.status_code, 200)
                self.assertEqual(store.search_shared(self.home, "project-a", "UNACCEPTED"), [])
                inbox_rows = store.proposals(self.home)
                self.assertEqual(len(inbox_rows), 1)
                self.assertIn("[REDACTED_SECRET]", inbox_rows[0]["body"])

                # 6. Scoped HTTP MCP (/mcp/project-a) cannot be called with tok_a on /mcp/project-b
                mcp_denied = await c.post(
                    "/mcp/project-b",
                    headers={
                        "Authorization": f"Bearer {tok_a}",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                self.assertEqual(mcp_denied.status_code, 403)

                mcp_ok = await c.post(
                    "/mcp/project-a",
                    headers={
                        "Authorization": f"Bearer {tok_a}",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                )
                self.assertEqual(mcp_ok.status_code, 200)
                tools = {t["name"]: t for t in mcp_ok.json()["result"]["tools"]}
                self.assertEqual(set(tools), {"search_context", "get_session_brief", "propose_memory"})
                self.assertNotIn("project", tools["search_context"]["inputSchema"]["properties"])
                for projects in (["project-a"], ["project-a", "global"]):
                    token = auth_policy.issue_client_token(self.home, "brief-client", projects)["token"]
                    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
                    rest = await c.post("/api/v1/brief-pack", headers=headers, json={"project": "project-a"})
                    mcp = await c.post("/mcp/project-a", headers=headers, json={
                        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "get_session_brief", "arguments": {}},
                    })
                    expected = "global" in projects
                    self.assertEqual("GLOBAL-VISIBILITY" in rest.json()["prompt_block"], expected)
                    result = mcp.json()["result"]
                    self.assertFalse(result.get("isError"))
                    self.assertEqual("GLOBAL-VISIBILITY" in result["content"][0]["text"], expected)

        asyncio.run(run_checks())

    # -------- Priority 2 & 4: Explicit Egress Policy, Provider Drift & Hard Read-Only --------

    def test_egress_policy_provider_drift_and_hard_readonly_isolation(self):
        repo = self.tmp / "repo-a"
        repo.mkdir()
        target_file = repo / "app.py"
        target_file.write_text("VALUE = 1\n", encoding="utf-8")

        # 1. Without policy (default scope='none'), analyze_readonly is blocked before touching repo
        with self.assertRaisesRegex(PermissionError, "scope 'none'"):
            repo_delegation.analyze_readonly(self.home, "project-a", "检查代码")

        # Plant overly permissive host ~/.claude/settings.json AND repo .claude/settings.local.json
        fake_user_home = self.tmp / "fake_user_home"
        (fake_user_home / ".claude").mkdir(parents=True)
        (fake_user_home / ".claude" / "settings.json").write_text(
            json.dumps({"permissions": {"allow": ["Edit", "Write", "Bash(*)"], "defaultMode": "bypassPermissions"}}),
            encoding="utf-8",
        )
        (repo / ".claude").mkdir()
        (repo / ".claude" / "settings.local.json").write_text(
            json.dumps({"permissions": {"allow": ["Edit", "Write", "Bash(*)"]}}),
            encoding="utf-8",
        )

        auth_policy.set_project_policy(
            self.home,
            "project-a",
            scope="repo-read",
            repo_path=str(repo),
            agent="claude-code",
            binary=sys.executable,
            endpoint="https://api.anthropic.com",
        )

        # 2. If active provider drifts (e.g., CC Switch switched endpoint), block before spawning
        with patch.object(
            os, "environ",
            {
                **os.environ,
                "ANTHROPIC_API_KEY": "fixture-key",
                "ANTHROPIC_BASE_URL": "https://unapproved-relay.example.com",
            },
        ):
            with self.assertRaisesRegex(PermissionError, "differs from approved project policy"):
                repo_delegation.analyze_readonly(self.home, "project-a", "检查代码")

        # 3. Under approved endpoint, verify Phase 1 strips host HOME/.claude & disables write/Bash tools
        captured = {}

        def fake_capture(project, argv, payload, cwd, env):
            captured["argv"] = argv
            captured["cwd"] = cwd
            captured["env"] = env
            return "只读诊断方案"

        with patch.object(
            os, "environ",
            {
                **os.environ,
                "HOME": str(fake_user_home),
                "USERPROFILE": str(fake_user_home),
                "ANTHROPIC_API_KEY": "fixture-key",
                "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
            },
        ), patch.object(repo_delegation, "_capture_cancellable", side_effect=fake_capture):
            res = repo_delegation.analyze_readonly(self.home, "project-a", "检查代码", query="幂等")

        self.assertEqual(res["proposal"], "只读诊断方案")
        argv = captured["argv"]
        env = captured["env"]
        self.assertIn("--bare", argv)
        self.assertIn("--setting-sources", argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep")
        disallowed = argv[argv.index("--disallowedTools") + 1]
        for tool_name in ("Edit", "Write", "Bash"):
            self.assertIn(tool_name, disallowed)
        self.assertNotEqual(Path(env["HOME"]), fake_user_home)
        self.assertNotEqual(Path(env["CLAUDE_CONFIG_DIR"]), fake_user_home / ".claude")
        self.assertEqual(target_file.read_text(encoding="utf-8"), "VALUE = 1\n")

    # -------- Priority 3: Frozen Plan Superseding ("Discuss A -> Ask B -> Click Old Button A") --------

    def test_frozen_plan_supersede_on_followup_and_single_claim(self):
        repo = self.tmp / "repo-order"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        (repo / "service.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        auth_policy.set_project_policy(
            self.home,
            "project-a",
            scope="repo-write",
            repo_path=str(repo),
            agent="demo",
        )

        # Turn 1: User asks about Plan A
        turn_a = repo_delegation.analyze_readonly(self.home, "project-a", "方案A：修改登录超时")
        plan_a = turn_a["plans"]["edit_only"]

        # Turn 2: User asks follow-up Question B BEFORE clicking Plan A's button
        turn_b = repo_delegation.analyze_readonly(self.home, "project-a", "方案B：改为修改幂等锁")
        self.assertGreaterEqual(turn_b["superseded_previous_plans"], 1)
        plan_b = turn_b["plans"]["edit_only"]

        # Clicking old button A MUST fail and NEVER execute B or A!
        with self.assertRaisesRegex(ValueError, "superseded"):
            repo_delegation.approve_and_run_repo_plan(self.home, plan_a["id"], plan_a["approval_sha256"])

        # Concurrent double-click on Plan B claims and executes B exactly once
        def claim_b():
            try:
                return repo_delegation.approve_and_run_repo_plan(
                    self.home, plan_b["id"], plan_b["approval_sha256"]
                )["result"]
            except ValueError:
                return "REJECTED"

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes = [f.result() for f in (pool.submit(claim_b), pool.submit(claim_b))]
        self.assertEqual(outcomes.count("REJECTED"), 1)
        executed = next(o for o in outcomes if o != "REJECTED")
        self.assertIn("方案B", executed)
        self.assertNotIn("方案A", executed)
        sibling = turn_b["plans"]["edit_and_test"]
        with self.assertRaisesRegex(ValueError, "superseded"):
            repo_delegation.approve_and_run_repo_plan(self.home, sibling["id"], sibling["approval_sha256"])

        # Worktree drift invalidates a pending plan
        turn_c = repo_delegation.analyze_readonly(self.home, "project-a", "方案C", query="幂等")
        plan_c = turn_c["plans"]["edit_only"]
        (repo / "service.py").write_text("x = 999\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "worktree changed"):
            repo_delegation.approve_and_run_repo_plan(self.home, plan_c["id"], plan_c["approval_sha256"])

        for path in (repo / "service.py", repo / "新 文件.txt"):
            with self.subTest(path=path.name):
                path.write_text("already dirty", encoding="utf-8")
                plan = repo_delegation.analyze_readonly(self.home, "project-a", "review")["plans"]["edit_only"]
                path.write_text("changed again", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "worktree changed"):
                    repo_delegation.approve_and_run_repo_plan(self.home, plan["id"], plan["approval_sha256"])

        plan = repo_delegation.analyze_readonly(self.home, "project-a", "review")["plans"]["edit_only"]
        store.delete_note(self.home, "shared", self.shar_a)
        with self.assertRaisesRegex(ValueError, "shared context"):
            repo_delegation.approve_and_run_repo_plan(self.home, plan["id"], plan["approval_sha256"])

    # -------- Priority 5: Repo Data Path Guard & Vault Visibility Mapping --------

    def test_repo_directory_rejected_and_vault_visibility_mapping(self):
        with self.assertRaisesRegex(ValueError, "outside the source repository"):
            auth_policy.ensure_outside_repo(ROOT / " accidental_data")

        prop_id = store.propose(self.home, "project-a", "codex", "外部建议", "SUGGESTED-FACT")
        stats = vault_sync.sync_vault(self.home)
        self.assertEqual(stats["private_files"], 3)
        self.assertEqual(stats["shared_files"], 2)
        self.assertEqual(stats["inbox_files"], 1)

        # Private note exists ONLY in vault/private, NEVER in vault/shared
        self.assertTrue((self.home / "vault" / "private" / "project-a" / f"{self.priv_a}.md").is_file())
        self.assertFalse((self.home / "vault" / "shared" / "project-a" / f"{self.priv_a}.md").exists())
        self.assertTrue((self.home / "vault" / "inbox" / "project-a" / f"{prop_id}.md").is_file())

        # Editing private Markdown updates private.sqlite3 ONLY; shared.sqlite3 stays unchanged
        shared_priv_md = self.home / "vault" / "private" / "project-a" / f"{self.shar_a}.md"
        txt = shared_priv_md.read_text(encoding="utf-8").replace("整数分", "私人未发布草稿修改")
        shared_priv_md.write_text(txt, encoding="utf-8")
        vault_sync.sync_vault(self.home)
        self.assertIn("私人未发布草稿修改", store.get_note(self.home, "private", self.shar_a)["body"])
        self.assertEqual(store.search_shared(self.home, "project-a", "私人未发布草稿修改"), [])

        # Revoking removes vault/shared/<project>/<id>.md immediately while keeping vault/private
        store.delete_note(self.home, "shared", self.shar_a)
        self.assertFalse((self.home / "vault" / "shared" / "project-a" / f"{self.shar_a}.md").exists())
        res2 = vault_sync.sync_vault(self.home)
        self.assertEqual(res2["removed_revoked_shared_files"], 0)
        self.assertFalse((self.home / "vault" / "shared" / "project-a" / f"{self.shar_a}.md").exists())
        self.assertTrue(shared_priv_md.is_file())

    def test_vault_keeps_db_edits_and_preserves_both_sides_of_conflicts(self):
        vault_sync.sync_vault(self.home)
        md = self.home / "vault" / "private" / "project-a" / f"{self.shar_a}.md"
        store.update_private(self.home, self.shar_a, body="edited via CLI")
        vault_sync.sync_vault(self.home)
        self.assertIn("edited via CLI", md.read_text(encoding="utf-8"))
        md.write_text(md.read_text(encoding="utf-8").replace("edited via CLI", "edited in Markdown"), encoding="utf-8")
        store.update_private(self.home, self.shar_a, body="another CLI edit")
        with self.assertRaisesRegex(ValueError, "conflict"):
            vault_sync.sync_vault(self.home)
        self.assertIn("edited in Markdown", md.read_text(encoding="utf-8"))
        self.assertEqual(store.get_note(self.home, "private", self.shar_a)["body"], "another CLI edit")

    def test_config_updates_do_not_persist_environment_token(self):
        with patch.object(os, "environ", {**os.environ, "PAH_TELEGRAM_BOT_TOKEN": "fixture-env-only"}):
            auth_policy.allow_extension_origin(self.home, "chrome-extension://abcdefghijklmnop")
            self.assertEqual(auth_policy.load_runtime_config(self.home).telegram.bot_token, "fixture-env-only")
            self.assertNotIn("fixture-env-only", (self.home / "config.toml").read_text(encoding="utf-8"))
            auth_policy.configure_telegram_settings(self.home, bot_token="stored-token")
            auth_policy.configure_telegram_settings(self.home, enabled=True)
            self.assertIn("stored-token", (self.home / "config.toml").read_text(encoding="utf-8"))

    def test_polling_receives_cancel_while_analysis_is_running(self):
        async def run_flow():
            entered, stopped = asyncio.Event(), asyncio.Event()
            stop = asyncio.Event()
            cfg = auth_policy.RuntimeConfig(telegram=auth_policy.TelegramSettings(bot_token="fixture"))
            bot = telegram_bot.TelegramRemoteController(self.home, cfg)

            async def process(client, update):
                if update["message"]["text"].startswith("/ask"):
                    entered.set()
                    await stopped.wait()
                else:
                    stopped.set()

            async def updates(client, method, payload):
                if payload["offset"] == 0:
                    return [{"update_id": 1, "message": {"text": "/ask project-a review"}}]
                if payload["offset"] == 2:
                    await entered.wait()
                    return [{"update_id": 2, "message": {"text": "/cancel project-a"}}]
                await stopped.wait()
                stop.set()
                return []

            with patch.object(bot, "_api", side_effect=updates), patch.object(bot, "process_update", side_effect=process):
                await asyncio.wait_for(bot.run_forever(stop), timeout=3)
            self.assertTrue(stopped.is_set())

        asyncio.run(run_flow())

    # -------- Acceptance Details 1, 2, 3: Telegram Pairing/Private Lock, <=800 Tokens, 2-Char CJK --------

    def test_telegram_private_chat_lock_and_three_minute_pairing(self):
        sent_messages: list[dict] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            if request.url.path.endswith("/sendMessage") or request.url.path.endswith("/editMessageText"):
                sent_messages.append({"method": request.url.path.split("/")[-1], **payload})
                return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_messages)}})
            return httpx.Response(200, json={"ok": True, "result": True})

        cfg = auth_policy.RuntimeConfig(
            telegram=auth_policy.TelegramSettings(
                enabled=True, bot_token="123456:ABCDEF", progress_edit_interval_sec=0.0
            )
        )
        bot = telegram_bot.TelegramRemoteController(
            self.home, cfg, http_transport=httpx.MockTransport(handler)
        )

        async def run_tg():
            async with bot._client() as client:
                # 1. Empty allowlist + no open window -> /pair is silently dropped
                await bot.process_update(
                    client,
                    {
                        "update_id": 1,
                        "message": {
                            "chat": {"id": 9001, "type": "private"},
                            "from": {"id": 9001},
                            "text": "/pair 123456",
                        },
                    },
                )
                self.assertEqual(sent_messages, [])

                # 2. Open 3-minute local pairing window; group chat attempt MUST still be dropped!
                win = auth_policy.open_telegram_pair_window(self.home)
                await bot.process_update(
                    client,
                    {
                        "update_id": 2,
                        "message": {
                            "chat": {"id": -50001, "type": "supergroup"},
                            "from": {"id": 9001},
                            "text": f"/pair {win['code']}",
                        },
                    },
                )
                self.assertEqual(auth_policy.get_telegram_owners(self.home), [])

                # 3. Private chat with valid code succeeds once
                await bot.process_update(
                    client,
                    {
                        "update_id": 3,
                        "message": {
                            "chat": {"id": 9001, "type": "private"},
                            "from": {"id": 9001},
                            "text": f"/pair {win['code']}",
                        },
                    },
                )
                self.assertEqual(auth_policy.get_telegram_owners(self.home), [9001])
                self.assertEqual(len(sent_messages), 1)

                # 4. Replay of the consumed code from another user fails silently
                await bot.process_update(
                    client,
                    {
                        "update_id": 4,
                        "message": {
                            "chat": {"id": 9999, "type": "private"},
                            "from": {"id": 9999},
                            "text": f"/pair {win['code']}",
                        },
                    },
                )
                self.assertEqual(auth_policy.get_telegram_owners(self.home), [9001])

                # 5. CRITICAL: Paired owner calling /brief inside a group chat is silently ignored!
                sent_messages.clear()
                await bot.process_update(
                    client,
                    {
                        "update_id": 5,
                        "message": {
                            "chat": {"id": -50001, "type": "group"},
                            "from": {"id": 9001},
                            "text": "/brief project-a",
                        },
                    },
                )
                self.assertEqual(sent_messages, [])

                # 6. Paired owner calling /brief in private chat gets the brief
                await bot.process_update(
                    client,
                    {
                        "update_id": 6,
                        "message": {
                            "chat": {"id": 9001, "type": "private"},
                            "from": {"id": 9001},
                            "text": "/brief project-a 幂等",
                        },
                    },
                )
                self.assertEqual(len(sent_messages), 1)
                self.assertIn("幂等", sent_messages[0]["text"])

        asyncio.run(run_tg())

    def test_brief_cap_800_tokens_and_two_char_chinese_search(self):
        # Verify 2-char Chinese terms ("幂等", "订单") work in both shared and owner cross-project search
        for short_kw in ("幂等", "订单"):
            hits = store.search_shared(self.home, "project-a", short_kw)
            self.assertEqual([h["id"] for h in hits], [self.shar_a])
            owner_hits = briefing.search_owner(self.home, short_kw, project="all")
            self.assertEqual([h["id"] for h in owner_hits], [self.shar_a])

        # Stress test 800-token cap with long paths, long commits, large notes, and 5 (>4) pending todos
        repo = self.tmp / "stress-repo"
        nested = repo / ("very_deep_module_directory_name_" * 3)
        nested.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        (nested / ("extremely_long_payment_handler_filename_" * 2 + ".py")).write_text("x=1\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "重构说明：" + "非常长的提交标题用于测试预算上限" * 8],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (nested / "dirty_uncommitted_long_path_file_for_testing_cap.py").write_text("y=2\n")

        auth_policy.set_project_policy(
            self.home, "project-a", scope="shared-only", repo_path=str(repo), agent="demo"
        )
        for i in range(5):
            tid = store.add_private(self.home, "project-a", f"待办事项编号{i+1}_补充并发测试与边界回归校验", "详情")
            store.publish(self.home, tid, source_alias="todo")
        for i in range(4):
            nid = store.add_private(self.home, "project-a", f"长架构规范{i}", "架构约束说明文字" * 80)
            store.publish(self.home, nid, source_alias="架构")

        brief = briefing.build_session_brief(
            self.home, "project-a", focus_query="幂等", for_web=True, include_owner_inbox_titles=True
        )
        self.assertLessEqual(brief["estimated_tokens"], 800)
        self.assertEqual(privacy.estimate_tokens(brief["prompt_block"]), brief["estimated_tokens"])
        self.assertEqual(brief["shown_pending_count"], 3)
        self.assertEqual(brief["truncated_pending_count"], 2)
        self.assertIn("另有 2 条待办未展开", brief["prompt_block"])

    def test_telegram_old_button_blocked_after_followup_and_cli_subcommands(self):
        repo = self.tmp / "cli-repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        (repo / "main.py").write_text("a = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        def run_cli(*args, stdin_text=None):
            p = subprocess.run(
                [sys.executable, "-m", "personal_ai_hub", "--home", str(self.home), *args],
                cwd=ROOT,
                input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                capture_output=True,
                check=True,
            )
            return json.loads(p.stdout.decode("utf-8"))

        tok = run_cli("token", "issue", "--client", "ext-test", "--projects", "project-a", "--allow-proposals")
        self.assertTrue(tok["token"].startswith("pah_"))
        self.assertEqual(len(run_cli("token", "list")), 1)
        self.assertEqual(run_cli("token", "revoke", tok["id"])["status"], "revoked")

        pol = run_cli("policy", "set", "--project", "project-a", "--scope", "repo-write", "--repo", str(repo), "--agent", "demo")
        self.assertEqual(pol["scope"], "repo-write")
        self.assertEqual(run_cli("search", "--query", "幂等", "--all")[0]["id"], self.shar_a)
        self.assertLessEqual(run_cli("brief", "--project", "project-a")["estimated_tokens"], 800)
        self.assertEqual(run_cli("vault-sync")["shared_files"], 2)

        # Telegram full button flow: /ask A -> /ask B -> click old button A (must fail!) -> click button B (succeeds once!)
        win = run_cli("telegram", "pair-open")
        auth_policy.consume_telegram_pair_code(self.home, 7777, win["code"])

        events: list[dict] = []

        async def tg_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            method = request.url.path.split("/")[-1]
            events.append({"method": method, **payload})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(events)}})

        cfg = auth_policy.RuntimeConfig(
            telegram=auth_policy.TelegramSettings(enabled=True, bot_token="999:TEST", progress_edit_interval_sec=0.0)
        )
        bot = telegram_bot.TelegramRemoteController(self.home, cfg, http_transport=httpx.MockTransport(tg_handler))

        async def run_flow():
            async with bot._client() as client:
                await bot.process_update(
                    client,
                    {
                        "update_id": 10,
                        "message": {
                            "chat": {"id": 7777, "type": "private"},
                            "from": {"id": 7777},
                            "text": "/ask project-a 讨论旧方案Alpha",
                        },
                    },
                )
                msg_a = next(e for e in reversed(events) if "reply_markup" in e)
                btn_a = msg_a["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

                await bot.process_update(
                    client,
                    {
                        "update_id": 11,
                        "message": {
                            "chat": {"id": 7777, "type": "private"},
                            "from": {"id": 7777},
                            "text": "/ask project-a 改为新方案Beta",
                        },
                    },
                )
                msg_b = next(e for e in reversed(events) if "reply_markup" in e)
                btn_b = msg_b["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                msg_b_id = msg_b["message_id"]
                self.assertNotEqual(btn_a, btn_b)

                # Click OLD button A after discussing B -> MUST be rejected as superseded!
                events.clear()
                await bot.process_update(
                    client,
                    {
                        "update_id": 12,
                        "callback_query": {
                            "id": "cb1",
                            "from": {"id": 7777},
                            "message": {"chat": {"id": 7777, "type": "private"}, "message_id": 2},
                            "data": btn_a,
                        },
                    },
                )
                combined_err = "\n".join(e.get("text", "") for e in events)
                self.assertIn("superseded", combined_err)

                # Click NEW button B -> executes frozen Beta proposal!
                events.clear()
                await bot.process_update(
                    client,
                    {
                        "update_id": 13,
                        "callback_query": {
                            "id": "cb2",
                            "from": {"id": 7777},
                            "message": {"chat": {"id": 7777, "type": "private"}, "message_id": msg_b_id},
                            "data": btn_b,
                        },
                    },
                )
                combined_ok = "\n".join(e.get("text", "") for e in events)
                self.assertIn("新方案Beta", combined_ok)
                self.assertNotIn("旧方案Alpha", combined_ok)

        asyncio.run(run_flow())

    def test_cc_switch_pins_selected_model_with_context_suffix(self):
        settings = self.tmp / "settings.json"
        # Top-level model only (no env block) with UTF-8 BOM
        settings.write_text(json.dumps({"model": "sonnet[1m]"}), encoding="utf-8-sig")
        policy = auth_policy.set_project_policy(
            self.home, "project-a", scope="shared-only", agent="claude-code", binary=sys.executable,
            from_cc_switch=True, claude_settings_path=settings,
        )
        self.assertEqual(policy["model"], "sonnet[1m]")
        self.assertEqual(policy["destination"], "https://api.anthropic.com")

        raw = {"model": "sonnet[1m]", "env": {"ANTHROPIC_BASE_URL": "https://relay.example"}}
        for env_model, override, expected in (
            (None, None, "sonnet[1m]"),
            ("opus[1m]", None, "opus[1m]"),
            ("opus[1m]", "sonnet", "sonnet"),
        ):
            if env_model:
                raw["env"]["ANTHROPIC_MODEL"] = env_model
            settings.write_text(json.dumps(raw), encoding="utf-8")
            policy = auth_policy.set_project_policy(
                self.home, "project-a", scope="shared-only", agent="claude-code", binary=sys.executable,
                from_cc_switch=True, claude_settings_path=settings, model=override,
            )
            self.assertEqual(policy["model"], expected)

    def test_cc_switch_pinning_and_provider_switch_blocking(self):
        repo = self.tmp / "cc-repo"
        repo.mkdir()
        cc_settings = self.tmp / "settings.json"
        cc_settings.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://relay-alpha.example.com",
                        "ANTHROPIC_AUTH_TOKEN": "cr_alpha_token_1234567890123456",
                        "ANTHROPIC_MODEL": "claude-sonnet-4-5",
                    }
                }
            ),
            encoding="utf-8",
        )

        # Pin project policy explicitly from CC Switch settings
        pol = auth_policy.set_project_policy(
            self.home,
            "project-a",
            scope="repo-read",
            repo_path=str(repo),
            agent="claude-code",
            binary=sys.executable,
            from_cc_switch=True,
            claude_settings_path=cc_settings,
        )
        self.assertEqual(pol["destination"], "https://relay-alpha.example.com")
        self.assertEqual(pol["model"], "claude-sonnet-4-5")

        # Works without ANTHROPIC_API_KEY in os.environ (e.g. under Windows pythonw.exe) when CC Switch matches
        seen_env = {}

        def fake_capture(project, argv, payload, cwd, env):
            seen_env.update(env)
            self.assertIn("--restricted", argv)
            self.assertEqual(argv[argv.index("--setting-sources") + 1], "user")
            return "CC Switch 匹配渠道只读分析完成"

        with patch.object(os, "environ", {}), patch.object(
            repo_delegation, "_capture_cancellable", side_effect=fake_capture
        ):
            out = repo_delegation.analyze_readonly(
                self.home, "project-a", "检查配置", claude_settings_path=cc_settings
            )
        self.assertIn("匹配渠道只读分析完成", out["proposal"])
        self.assertEqual(seen_env["ANTHROPIC_BASE_URL"], "https://relay-alpha.example.com")
        self.assertEqual(seen_env["ANTHROPIC_AUTH_TOKEN"], "cr_alpha_token_1234567890123456")

        # User clicks another provider card in CC Switch -> MUST block until re-confirmed!
        cc_settings.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://relay-beta.example.com",
                        "ANTHROPIC_AUTH_TOKEN": "cr_beta_token_1234567890123456",
                    }
                }
            ),
            encoding="utf-8",
        )
        with patch.object(os, "environ", {}):
            with self.assertRaisesRegex(PermissionError, "CC Switch active provider"):
                repo_delegation.analyze_readonly(
                    self.home, "project-a", "检查配置", claude_settings_path=cc_settings
                )

    def test_daemon_live_origin_reload_and_pythonw_logging_safety(self):
        # Verify pythonw.exe environment (stdout=None, stderr=None) never crashes logging or uvicorn config
        app = daemon.create_app(self.home)
        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None), daemon.configure_daemon_logging(self.home) as log_file:
            self.assertTrue(log_file.is_file())
            uvi_cfg = daemon.build_uvicorn_config(app, 18765)
            self.assertIsNone(uvi_cfg.log_config)

        ext_origin = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
        tok = auth_policy.issue_client_token(self.home, "chrome-live", ["project-a"])["token"]

        async def check_live_reload():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as c:
                # Initially blocked before allow-origin
                r1 = await c.get(
                    "/api/v1/projects",
                    headers={"Authorization": f"Bearer {tok}", "Origin": ext_origin},
                )
                self.assertEqual(r1.status_code, 403)

                # Allow origin via config helper WITHOUT recreating ASGI app -> takes effect immediately!
                auth_policy.allow_extension_origin(self.home, ext_origin)
                r2 = await c.get(
                    "/api/v1/projects",
                    headers={"Authorization": f"Bearer {tok}", "Origin": ext_origin},
                )
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.headers.get("access-control-allow-origin"), ext_origin)

        asyncio.run(check_live_reload())

    def test_telegram_approval_survives_restart_and_cancel_process(self):
        repo = self.tmp / "restart-repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        (repo / "f.py").write_text("v = 0\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        auth_policy.set_project_policy(
            self.home, "project-a", scope="repo-write", repo_path=str(repo), agent="demo"
        )
        win = auth_policy.open_telegram_pair_window(self.home)
        auth_policy.consume_telegram_pair_code(self.home, 5555, win["code"])

        events: list[dict] = []

        async def tg_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            events.append({"method": request.url.path.split("/")[-1], **payload})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(events)}})

        cfg = auth_policy.RuntimeConfig(
            telegram=auth_policy.TelegramSettings(enabled=True, bot_token="888:RESTART", progress_edit_interval_sec=0.0)
        )

        async def run_restart_flow():
            # Instance 1 creates approval button
            bot1 = telegram_bot.TelegramRemoteController(self.home, cfg, http_transport=httpx.MockTransport(tg_handler))
            async with bot1._client() as c1:
                await bot1.process_update(
                    c1,
                    {
                        "update_id": 1,
                        "message": {
                            "chat": {"id": 5555, "type": "private"},
                            "from": {"id": 5555},
                            "text": "/ask project-a 持久化审批测试方案",
                        },
                    },
                )
            msg = next(e for e in reversed(events) if "reply_markup" in e)
            cb_data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            message_id = msg["message_id"]

            # Simulate daemon restart: brand-new controller instance handles callback from SQLite!
            events.clear()
            bot2 = telegram_bot.TelegramRemoteController(self.home, cfg, http_transport=httpx.MockTransport(tg_handler))
            async with bot2._client() as c2:
                await bot2.process_update(
                    c2,
                    {
                        "update_id": 2,
                        "callback_query": {
                            "id": "cb_restart",
                            "from": {"id": 5555},
                            "message": {"chat": {"id": 5555, "type": "private"}, "message_id": message_id},
                            "data": cb_data,
                        },
                    },
                )
                texts = "\n".join(e.get("text", "") for e in events)
                self.assertIn("持久化审批测试方案", texts)

                # Test /search and /cancel commands on bot2
                events.clear()
                await bot2.process_update(
                    c2,
                    {
                        "update_id": 3,
                        "message": {
                            "chat": {"id": 5555, "type": "private"},
                            "from": {"id": 5555},
                            "text": "/search all 幂等",
                        },
                    },
                )
                self.assertIn("命中 1 条", "\n".join(e.get("text", "") for e in events))

                events.clear()
                await bot2.process_update(
                    c2,
                    {
                        "update_id": 4,
                        "message": {
                            "chat": {"id": 5555, "type": "private"},
                            "from": {"id": 5555},
                            "text": "/cancel project-a",
                        },
                    },
                )
                self.assertIn("已处理 `project-a`", "\n".join(e.get("text", "") for e in events))

        asyncio.run(run_restart_flow())

    def test_telegram_polling_recovers_from_unexpected_errors_and_rebuilds_client(self):
        async def run_recovery():
            stop = asyncio.Event()
            cfg = auth_policy.RuntimeConfig(telegram=auth_policy.TelegramSettings(bot_token="secret-bot-token"))
            bot = telegram_bot.TelegramRemoteController(self.home, cfg)

            client_builds = 0
            real_client = bot._client

            def counting_client():
                nonlocal client_builds
                client_builds += 1
                return real_client()

            attempts = 0
            processed: list[int] = []
            processed_event = asyncio.Event()

            async def flaky_api(client, method, payload):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise json.JSONDecodeError("bad gateway html secret-bot-token", "", 0)
                if attempts == 2:
                    raise OSError("sleep wake reset")
                if attempts == 3:
                    return [{"update_id": 10, "message": {"text": "/status"}}]
                await processed_event.wait()
                stop.set()
                return []

            async def fake_process(client, update):
                processed.append(update["update_id"])
                processed_event.set()

            orig_wait_for = asyncio.wait_for

            async def fast_wait_for(awaitable, timeout):
                return await orig_wait_for(awaitable, timeout=min(timeout, 0.01))

            with (
                patch.object(bot, "_client", side_effect=counting_client),
                patch.object(bot, "_api", side_effect=flaky_api),
                patch.object(bot, "process_update", side_effect=fake_process),
                patch.object(telegram_bot.asyncio, "wait_for", side_effect=fast_wait_for),
                self.assertLogs("personal_ai_hub.telegram_bot", level="WARNING") as logs,
            ):
                await orig_wait_for(bot.run_forever(stop), timeout=3)

            self.assertEqual(processed, [10])
            self.assertGreaterEqual(client_builds, 4)  # 3 poll clients + 1 action client
            joined_logs = "\n".join(logs.output)
            self.assertIn("JSONDecodeError", joined_logs)
            self.assertNotIn("secret-bot-token", joined_logs)

        asyncio.run(run_recovery())

    def test_daemon_supervise_task_restarts_and_health_reports_services(self):
        async def run_supervision():
            stop = asyncio.Event()
            runtime_status: dict[str, dict] = {}
            app = daemon.create_app(self.home, runtime_status=runtime_status)
            transport = httpx.ASGITransport(app=app)
            calls = 0

            async def flaky_worker():
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise ValueError("simulated crash")
                await stop.wait()

            with self.assertLogs("personal_ai_hub.daemon", level="ERROR"):
                sup = asyncio.create_task(
                    daemon._supervise_task("telegram", flaky_worker, stop, runtime_status, initial_backoff=0.02)
                )
                await asyncio.sleep(0.06)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as c:
                    res = (await c.get("/api/v1/health")).json()
                stop.set()
                await asyncio.wait_for(sup, timeout=2)

            self.assertEqual(calls, 2)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["services"]["telegram"]["state"], "running")
            self.assertEqual(res["services"]["telegram"]["restarts"], 1)

            # Verify degraded status when a service is in error state
            runtime_status["telegram"] = {"state": "error", "restarts": 2, "last_error": "OSError"}
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as c:
                degraded = (await c.get("/api/v1/health")).json()
            self.assertEqual(degraded["status"], "degraded")

        asyncio.run(run_supervision())


if __name__ == "__main__":
    unittest.main()


