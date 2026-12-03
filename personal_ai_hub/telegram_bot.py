"""Private-chat-only Telegram remote controller with persistent frozen approvals, live ticker, and /cancel."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import httpx

from . import auth_policy, briefing, delegation, reminders, repo_delegation, router, store
from .git_inspector import inspect_git_repo


def _omit_bot_request(record: logging.LogRecord) -> bool:
    # HTTPX's request log includes the full URL, including Telegram's bot token.
    return "https://api.telegram.org/bot" not in record.getMessage()


def split_message_chunks(text: str, max_chars: int = 3800) -> list[str]:
    if not text:
        return ["(empty)"]
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    rem = text
    while len(rem) > max_chars:
        cut = rem.rfind("\n\n", 0, max_chars)
        if cut < max_chars // 3:
            cut = rem.rfind("\n", 0, max_chars)
        if cut < max_chars // 3:
            cut = max_chars
        chunks.append(rem[:cut].rstrip())
        rem = rem[cut:].lstrip()
    if rem:
        chunks.append(rem)
    return chunks


class TelegramRemoteController:
    """Polls Telegram Bot API via httpx over optional local proxy; strictly ignores non-private chats."""

    def __init__(
        self,
        home: Path,
        cfg: auth_policy.RuntimeConfig | None = None,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.home = auth_policy.ensure_outside_repo(home)
        self.cfg = cfg or auth_policy.load_runtime_config(home)
        self._transport = http_transport
        self._offset = 0
        self._cancelled_through: dict[str, int] = {}
        self._last_edit_ts: dict[tuple[int, int], float] = {}

    def _client(self) -> httpx.AsyncClient:
        token = self.cfg.telegram.bot_token.strip()
        if not token:
            raise ValueError("telegram.bot_token is required")
        logging.getLogger("httpx").addFilter(_omit_bot_request)
        base_url = f"https://api.telegram.org/bot{token}"
        if self._transport is not None:
            return httpx.AsyncClient(base_url=base_url, transport=self._transport, timeout=35.0)
        proxy = self.cfg.telegram.proxy_url.strip() or None
        return httpx.AsyncClient(base_url=base_url, proxy=proxy, timeout=35.0)

    async def _api(self, client: httpx.AsyncClient, method: str, payload: dict[str, Any]) -> Any:
        resp = await client.post(f"/{method}", json=payload)
        if not resp.is_success:
            raise RuntimeError(f"Telegram {method} returned HTTP {resp.status_code}")
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(str(data.get("description") or "Telegram API error"))
        return data.get("result")

    async def _send_chunks(
        self,
        client: httpx.AsyncClient,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        chunks = split_message_chunks(text)
        last_msg_id: int | None = None
        for idx, chunk in enumerate(chunks):
            body: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if idx == len(chunks) - 1 and reply_markup is not None:
                body["reply_markup"] = reply_markup
            res = await self._api(client, "sendMessage", body)
            if isinstance(res, dict) and "message_id" in res:
                last_msg_id = int(res["message_id"])
        return last_msg_id

    async def _clear_keyboard(self, client: httpx.AsyncClient, chat_id: int, message_id: int | None) -> None:
        if message_id is None:
            return
        try:
            await self._api(
                client,
                "editMessageReplyMarkup",
                {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
            )
        except Exception:
            pass

    async def _edit_throttled(
        self,
        client: httpx.AsyncClient,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        force: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        key = (chat_id, message_id)
        now = time.monotonic()
        min_gap = self.cfg.telegram.progress_edit_interval_sec
        if not force and (now - self._last_edit_ts.get(key, 0.0)) < min_gap:
            return
        self._last_edit_ts[key] = now
        body: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]}
        if reply_markup is not None:
            body["reply_markup"] = reply_markup
        try:
            await self._api(client, "editMessageText", body)
        except Exception:
            pass

    async def _run_with_progress_ticker(
        self,
        client: httpx.AsyncClient,
        chat_id: int,
        message_id: int | None,
        prefix: str,
        func: Any,
        *args: Any,
    ) -> Any:
        """Run a blocking worker call in a thread while updating Telegram status safely (>=1.8s interval)."""
        done = asyncio.Event()
        started = time.monotonic()
        step = max(2.0, self.cfg.telegram.progress_edit_interval_sec)

        async def ticker() -> None:
            while not done.is_set():
                try:
                    await asyncio.wait_for(done.wait(), timeout=step)
                    break
                except asyncio.TimeoutError:
                    if message_id is not None:
                        elapsed = int(time.monotonic() - started)
                        await self._edit_throttled(
                            client,
                            chat_id,
                            message_id,
                            f"{prefix}（已运行 {elapsed}s，可发 /cancel <project> 中止）...",
                        )

        tick_task = asyncio.create_task(ticker())
        try:
            return await asyncio.to_thread(func, *args)
        finally:
            done.set()
            tick_task.cancel()
            await asyncio.gather(tick_task, return_exceptions=True)

    def _is_owner(self, user_id: int) -> bool:
        owners = auth_policy.get_telegram_owners(self.home)
        return user_id in owners

    async def process_update(self, client: httpx.AsyncClient, update: dict[str, Any]) -> None:
        """Process a single Telegram update enforcing private-chat lock and 3-minute pairing rule."""
        if "callback_query" in update:
            await self._handle_callback(client, update["callback_query"])
            return

        msg = update.get("message")
        if not isinstance(msg, dict):
            return

        # RULE 1: Unconditionally drop ALL non-private chats (even from authorized owner in a group!)
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return

        sender = msg.get("from") or {}
        user_id = sender.get("id")
        chat_id = chat.get("id")
        text = str(msg.get("text") or "").strip()
        if not isinstance(user_id, int) or not isinstance(chat_id, int) or not text:
            return

        # RULE 2: Owner allowlist check, with explicit exception ONLY for `/pair <code>` during active window
        if not self._is_owner(user_id):
            if text.startswith("/pair"):
                parts = text.split(maxsplit=1)
                code = parts[1].strip() if len(parts) > 1 else ""
                if code and auth_policy.consume_telegram_pair_code(self.home, user_id, code):
                    await self._send_chunks(
                        client,
                        chat_id,
                        f"🔐 配对成功！已绑定本人私聊 ID ({user_id})。\n发送 /projects 查看已授权项目，或发送 /brief <project> 查看简报。",
                    )
            return

        if text.startswith("/pair"):
            await self._send_chunks(client, chat_id, f"✅ 当前账号 ({user_id}) 已在授权白名单中。")
            return

        if text in ("/start", "/status"):
            policies = auth_policy.list_project_policies(self.home)
            p_summary = ", ".join(f"{p['project']}({p['scope']})" for p in policies) or "暂无外发策略"
            await self._send_chunks(
                client,
                chat_id,
                f"🟢 Personal AI Hub 私聊遥控在线\n• 已登记外发策略: {p_summary}\n\n"
                "指令:\n"
                "/projects — 查看项目列表\n"
                "/brief <project> [关键词] — 查看 <=800 Tokens 简报\n"
                "/search <project|all> <关键词> — 检索已发布共享库\n"
                "/diff <project> — 查看本地仓库未提交变更\n"
                "/note <project> <标题> | <内容> — 存入本地待审箱\n"
                "/ask <project> <问题> — 启动硬隔离只读分析与冻结审批\n"
                "/route <问题> — 经轻量模型路由给最合适的 Agent（支持 @claude/@codex/@agy/@openai/@deepseek）\n"
                "/remind [天数] — 立即检查本地 Obsidian 近期到期事项\n"
                "/cancel <project> — 中止运行中分析并作废该项目的待批单",
            )
            return

        if text.startswith("/remind"):
            parts = text.split(maxsplit=1)
            days = reminders.DEFAULT_LEAD_DAYS
            if len(parts) > 1 and parts[1].strip().isdigit():
                days = max(1, min(int(parts[1].strip()), 90))
            res = await asyncio.to_thread(
                reminders.check_and_notify,
                self.home,
                lead_days=days,
                dry_run=True,
                include_sent=True,
            )
            msg = res["message"] or f"✅ 未来 {days} 天内无到期提醒事项。"
            await self._send_chunks(client, chat_id, msg)
            return

        if text == "/projects":
            shared_notes = store.list_notes(self.home, "shared")
            proj_counts: dict[str, int] = {}
            for row in shared_notes:
                proj_counts[row["project"]] = proj_counts.get(row["project"], 0) + 1
            for pol in auth_policy.list_project_policies(self.home):
                proj_counts.setdefault(pol["project"], 0)
            if not proj_counts:
                await self._send_chunks(client, chat_id, "当前暂无已发布项目记录。")
                return
            lines = ["📂 可用项目:"]
            for p_slug in sorted(proj_counts):
                pol = auth_policy.get_project_policy(self.home, p_slug)
                lines.append(f"• {p_slug} (共享事实: {proj_counts[p_slug]} 条, 外发策略: {pol['scope']})")
            await self._send_chunks(client, chat_id, "\n".join(lines))
            return

        if text.startswith("/brief"):
            parts = text.split(maxsplit=2)
            if len(parts) < 2:
                await self._send_chunks(client, chat_id, "用法: /brief <project> [可选关键词]")
                return
            try:
                res = briefing.build_session_brief(
                    self.home,
                    parts[1],
                    focus_query=parts[2] if len(parts) > 2 else "",
                    for_web=False,
                    include_owner_inbox_titles=True,
                )
                await self._send_chunks(client, chat_id, res["prompt_block"])
            except Exception as exc:
                await self._send_chunks(client, chat_id, f"⚠️ 无法生成简报: {exc}")
            return

        if text.startswith("/search"):
            parts = text.split(maxsplit=2)
            if len(parts) < 3:
                await self._send_chunks(client, chat_id, "用法: /search <project|all> <关键词>")
                return
            try:
                hits = briefing.search_owner(self.home, parts[2], project=parts[1], include_private=False, limit=5)
                if not hits:
                    await self._send_chunks(client, chat_id, "未命中任何已发布记录。")
                    return
                lines = [f"🔎 命中 {len(hits)} 条已发布记录:"]
                for h in hits:
                    lines.append(f"• [{h['project']}] {h['title']}: {h['excerpt']}")
                await self._send_chunks(client, chat_id, "\n".join(lines))
            except Exception as exc:
                await self._send_chunks(client, chat_id, f"⚠️ 检索失败: {exc}")
            return

        if text.startswith("/diff"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2:
                await self._send_chunks(client, chat_id, "用法: /diff <project>")
                return
            try:
                pol = auth_policy.get_project_policy(self.home, parts[1])
                snap = inspect_git_repo(pol.get("repo_path") or None, include_diff_stat=True)
                await self._send_chunks(
                    client,
                    chat_id,
                    f"📊 {pol['project']} 仓库状态:\n{snap.format_compact()}\n\n{snap.diff_stat or '(无未提交 diff)'}",
                )
            except Exception as exc:
                await self._send_chunks(client, chat_id, f"⚠️ 查询失败: {exc}")
            return

        if text.startswith("/cancel"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2:
                await self._send_chunks(client, chat_id, "用法: /cancel <project>")
                return
            try:
                proj = store.slug(parts[1].strip())
                if isinstance(update.get("update_id"), int):
                    self._cancelled_through[proj] = update["update_id"]
                killed = repo_delegation.cancel_active_process(proj)
                sup_cnt = repo_delegation.supersede_pending_repo_plans(self.home, proj)
                stale_rows = auth_policy.pop_project_telegram_approvals(self.home, proj)
                for r in stale_rows:
                    await self._clear_keyboard(client, int(r["chat_id"]), r.get("message_id"))
                await self._send_chunks(
                    client,
                    chat_id,
                    f"🛑 已处理 `{proj}`：中止运行中进程={'是' if killed else '否'}，作废待批单 {sup_cnt} 份。",
                )
            except Exception as exc:
                await self._send_chunks(client, chat_id, f"⚠️ 中止失败: {exc}")
            return

        if text.startswith("/note"):
            rest = text[len("/note") :].strip()
            proj_part, _, note_rest = rest.partition(" ")
            if not proj_part or not note_rest.strip():
                await self._send_chunks(client, chat_id, "用法: /note <project> <标题> | <正文>")
                return
            if "|" in note_rest:
                title, _, body = note_rest.partition("|")
            else:
                title, body = note_rest[:48], note_rest
            try:
                pid = store.propose(self.home, proj_part, "telegram-owner", title.strip(), body.strip())
                await self._send_chunks(client, chat_id, f"📌 已存入 `{proj_part}` 本地待审箱 (ID: {pid[:12]}...)")
            except Exception as exc:
                await self._send_chunks(client, chat_id, f"⚠️ 记录失败: {exc}")
            return

        if text.startswith("/route"):
            q = text[len("/route") :].strip()
            if not q:
                await self._send_chunks(client, chat_id, "用法: /route <问题>（可加 @claude / @agy / @openai / @deepseek 前缀）")
                return
            await self._run_routed_question(client, chat_id, q)
            return

        if text.startswith("/ask"):
            rest = text[len("/ask") :].strip()
            proj_part, _, question = rest.partition(" ")
            if not proj_part or not question.strip():
                await self._send_chunks(client, chat_id, "用法: /ask <project> <要分析的问题>")
                return
            if update.get("update_id", 0) > self._cancelled_through.get(proj_part, -1):
                await self._run_readonly_and_offer_approval(client, chat_id, user_id, proj_part.strip(), question.strip())
            return

        live_cfg = auth_policy.load_runtime_config(self.home)
        if live_cfg.router.enabled and not text.startswith("/"):
            await self._run_routed_question(client, chat_id, text)
            return

        await self._send_chunks(
            client,
            chat_id,
            "请显式指定目标项目以防串项目操作，例如:\n`/ask <project> 排查登录超时原因`\n或 `/brief <project>`",
        )

    async def _run_routed_question(self, client: httpx.AsyncClient, chat_id: int, question: str) -> None:
        status_id = await self._send_chunks(client, chat_id, "🧭 正在由轻量路由器选择最合适的 Agent...")
        try:
            res = await self._run_with_progress_ticker(
                client,
                chat_id,
                status_id,
                "🧭 正在执行路由问答",
                router.ask,
                self.home,
                question,
            )
            rt = res["route"]
            ctx = res["context"]
            header = (
                f"🧭 [Route: {rt['agent']} | mode: {rt['mode']}"
                + (f" | project: {rt['project']}" if rt.get("project") else "")
                + (f" | obsidian: {ctx['obsidian_hits']}" if ctx.get("obsidian_hits") else "")
                + f"]\n理由: {rt['reason']}\n\n"
            )
            body = header + str(res.get("answer") or "(empty)")
            chunks = split_message_chunks(body)
            if status_id is not None:
                await self._edit_throttled(client, chat_id, status_id, chunks[0], force=True)
                for extra in chunks[1:]:
                    await self._send_chunks(client, chat_id, extra)
            else:
                await self._send_chunks(client, chat_id, body)
        except Exception as exc:
            err_msg = f"⚠️ 路由执行失败: {exc}"
            if status_id is not None:
                await self._edit_throttled(client, chat_id, status_id, err_msg, force=True)
            else:
                await self._send_chunks(client, chat_id, err_msg)

    async def _run_readonly_and_offer_approval(
        self,
        client: httpx.AsyncClient,
        chat_id: int,
        user_id: int,
        project: str,
        question: str,
    ) -> None:
        status_id = await self._send_chunks(client, chat_id, f"⏳ 正在校验 `{project}` 外发策略并启动硬隔离只读分析...")
        try:
            proj_slug = store.slug(project)
            stale_ui = auth_policy.pop_project_telegram_approvals(self.home, proj_slug)
            analysis = await self._run_with_progress_ticker(
                client,
                chat_id,
                status_id,
                f"🔍 正在对 `{proj_slug}` 执行硬隔离只读分析",
                repo_delegation.analyze_readonly,
                self.home,
                proj_slug,
                question,
            )
            for old_row in stale_ui:
                await self._clear_keyboard(client, int(old_row["chat_id"]), old_row.get("message_id"))
        except Exception as exc:
            err_msg = f"⚠️ 已阻断执行: {exc}"
            if status_id is not None:
                await self._edit_throttled(client, chat_id, status_id, err_msg, force=True)
            else:
                await self._send_chunks(client, chat_id, err_msg)
            return

        plans = analysis.get("plans") or {}
        proposal = analysis["proposal"]
        superseded = analysis.get("superseded_previous_plans", 0)
        sup_note = f"（已自动作废此前 {superseded} 份旧待批单）\n" if superseded else ""

        markup: dict[str, Any] | None = None
        plans_to_persist: list[dict[str, Any]] = []
        if "edit_only" in plans:
            edit_plan = plans["edit_only"]
            pid = edit_plan["id"]
            plans_to_persist.append(edit_plan)
            row1 = [{"text": f"✅ 批准修改 ({edit_plan['approval_sha256'][:6]})", "callback_data": f"run:{pid}"}]
            if "edit_and_test" in plans:
                t_plan = plans["edit_and_test"]
                tpid = t_plan["id"]
                plans_to_persist.append(t_plan)
                row1.append({"text": f"🧪 批准并测试 ({t_plan['approval_sha256'][:6]})", "callback_data": f"run:{tpid}"})
            row2 = [
                {"text": "📌 仅存待审箱", "callback_data": f"inbox:{pid}"},
                {"text": "❌ 取消", "callback_data": f"cancel:{pid}"},
            ]
            markup = {"inline_keyboard": [row1, row2]}

        full_reply = f"💡 [{analysis['project']} 只读分析方案]\n{sup_note}\n{proposal}"
        chunks = split_message_chunks(full_reply)
        final_msg_id = status_id
        if status_id is not None and len(chunks) == 1:
            await self._edit_throttled(client, chat_id, status_id, chunks[0], force=True, reply_markup=markup)
        else:
            if status_id is not None:
                await self._edit_throttled(client, chat_id, status_id, chunks[0], force=True)
                for extra in chunks[1:-1]:
                    await self._send_chunks(client, chat_id, extra)
                final_msg_id = await self._send_chunks(client, chat_id, chunks[-1], reply_markup=markup)
            else:
                final_msg_id = await self._send_chunks(client, chat_id, full_reply, reply_markup=markup)

        for p_item in plans_to_persist:
            auth_policy.save_telegram_approval(
                self.home,
                plan_id=p_item["id"],
                owner_user_id=user_id,
                chat_id=chat_id,
                message_id=final_msg_id,
                project=analysis["project"],
                approval_sha256=p_item["approval_sha256"],
                proposal_excerpt=proposal[:500],
                expires_at=p_item["expires_at"],
            )

    async def _handle_callback(self, client: httpx.AsyncClient, cb: dict[str, Any]) -> None:
        cb_id = cb.get("id")
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        sender = cb.get("from") or {}
        user_id = sender.get("id")

        if chat.get("type") != "private" or not isinstance(user_id, int) or not self._is_owner(user_id):
            return

        if cb_id:
            try:
                await self._api(client, "answerCallbackQuery", {"callback_query_id": cb_id})
            except Exception:
                pass

        data = str(cb.get("data") or "")
        action, _, plan_id = data.partition(":")
        if not plan_id or not store.IDENT.fullmatch(plan_id):
            return

        chat_id = int(chat["id"])
        msg_id = msg.get("message_id")
        bound = auth_policy.get_telegram_approval(self.home, plan_id)
        if not bound:
            # Check if the plan exists in dispatch.sqlite3 (e.g., superseded or already consumed)
            try:
                st = delegation.inspect(self.home, plan_id)["status"]
                await self._clear_keyboard(client, chat_id, msg_id)
                await self._send_chunks(client, chat_id, f"⚠️ 拒绝执行: plan was {st} (旧方案已失效或已处理)。")
            except Exception:
                await self._send_chunks(client, chat_id, "⚠️ 未找到对应的冻结审批单。")
            return

        if (bound["owner_user_id"] != user_id or bound["chat_id"] != chat_id
                or bound["message_id"] is None or bound["message_id"] != msg_id):
            return

        approval_sha256 = str(bound["approval_sha256"])
        proj = str(bound["project"])
        short_prop = str(bound["proposal_excerpt"])

        if action == "cancel":
            auth_policy.delete_telegram_approval(self.home, plan_id)
            await self._clear_keyboard(client, chat_id, msg_id)
            try:
                repo_delegation.dismiss_repo_plan(self.home, plan_id)
                await self._send_chunks(client, chat_id, f"❌ 已取消冻结计划 `{plan_id[:8]}`。")
            except Exception as exc:
                await self._send_chunks(client, chat_id, f"⚠️ 取消失败: {exc}")
            return

        if action == "inbox":
            auth_policy.delete_telegram_approval(self.home, plan_id)
            await self._clear_keyboard(client, chat_id, msg_id)
            try:
                repo_delegation.dismiss_repo_plan(self.home, plan_id)
                prop_id = store.propose(self.home, proj, "telegram-plan", "手机暂存方案", short_prop)
            except (ValueError, OSError) as exc:
                await self._send_chunks(client, chat_id, f"⚠️ 暂存失败: {exc}")
                return
            await self._send_chunks(client, chat_id, f"📌 方案已存入 `{proj}` 本地待审箱 (`{prop_id[:8]}`)，未修改代码。")
            return

        if action == "run":
            auth_policy.delete_telegram_approval(self.home, plan_id)
            await self._clear_keyboard(client, chat_id, msg_id)
            prog_id = await self._send_chunks(client, chat_id, f"✍️ 正在校验冻结指纹并单次执行 `{plan_id[:8]}`...")
            try:
                res = await self._run_with_progress_ticker(
                    client,
                    chat_id,
                    prog_id,
                    f"✍️ 正在 `{proj}` 中落地冻结方案 `{plan_id[:8]}`",
                    repo_delegation.approve_and_run_repo_plan,
                    self.home,
                    plan_id,
                    approval_sha256,
                )
            except Exception as exc:
                err_txt = f"⚠️ 拒绝或中止执行: {exc}"
                if prog_id is not None:
                    await self._edit_throttled(client, chat_id, prog_id, err_txt, force=True)
                else:
                    await self._send_chunks(client, chat_id, err_txt)
                return

            diff_part = f"\n\n📊 git diff --stat:\n{res['diff_stat']}" if res.get("diff_stat") else "\n\n(无工作区文件差异)"
            done_txt = f"✅ [{proj} 冻结方案已执行完毕]\n\n{res['result']}{diff_part}"
            if prog_id is not None and len(done_txt) <= 3800:
                await self._edit_throttled(client, chat_id, prog_id, done_txt, force=True)
            else:
                await self._send_chunks(client, chat_id, done_txt)

    async def poll_once(self, client: httpx.AsyncClient, timeout: int = 20, *, queue: asyncio.Queue | None = None) -> int:
        updates = await self._api(
            client,
            "getUpdates",
            {"offset": self._offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
        )
        if not isinstance(updates, list):
            return 0
        for upd in updates:
            if isinstance(upd, dict) and "update_id" in upd:
                self._offset = max(self._offset, int(upd["update_id"]) + 1)
                command = str((upd.get("message") or {}).get("text", "")).split(maxsplit=1)
                if queue is None or command[:1] == ["/cancel"]:
                    await self.process_update(client, upd)
                else:
                    await queue.put(upd)
        return len(updates)

    def _redact_token(self, text: str) -> str:
        token = self.cfg.telegram.bot_token.strip()
        return text.replace(token, "<redacted>") if token else text

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        logger = logging.getLogger(__name__)
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def process_in_order() -> None:
            while True:
                update = await queue.get()
                try:
                    async with self._client() as action_client:
                        await self.process_update(action_client, update)
                except Exception:
                    logger.warning("could not process Telegram update %s", update["update_id"], exc_info=True)

        async def reminder_loop() -> None:
            # Wait briefly on startup, then check periodically for unsent due-date reminders.
            initial_delay = 10.0
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=initial_delay)
                    return
                except asyncio.TimeoutError:
                    initial_delay = float(reminders.DEFAULT_CHECK_INTERVAL_SEC)
                try:
                    owners = sorted(auth_policy.get_telegram_owners(self.home))
                    if not owners:
                        continue
                    cfg = auth_policy.load_runtime_config(self.home, include_env=True)
                    all_due = await asyncio.to_thread(
                        reminders.scan_due_items, cfg.sources.obsidian_dirs
                    )
                    pending = await asyncio.to_thread(reminders.filter_unsent, self.home, all_due)
                    if not pending:
                        continue
                    msg = reminders.format_reminder_message(pending, cfg=cfg)
                    async with self._client() as rem_client:
                        for owner_id in owners:
                            await self._send_chunks(rem_client, owner_id, msg)
                    await asyncio.to_thread(reminders.mark_sent, self.home, pending)
                except Exception:
                    logger.warning("proactive reminder check failed", exc_info=True)

        worker = asyncio.create_task(process_in_order())
        rem_worker = asyncio.create_task(reminder_loop())
        poll_client: httpx.AsyncClient | None = None
        try:
            backoff = 1.5
            while not stop_event.is_set():
                if poll_client is None:
                    poll_client = self._client()
                try:
                    await self.poll_once(poll_client, timeout=20, queue=queue)
                    backoff = 1.5
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Telegram poll failed (%s: %s); rebuilding HTTP client and retrying in %.1fs",
                        type(exc).__name__,
                        self._redact_token(str(exc)),
                        backoff,
                    )
                    try:
                        await poll_client.aclose()
                    except Exception:
                        pass
                    poll_client = None
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                    except asyncio.TimeoutError:
                        backoff = min(30.0, backoff * 2)
        finally:
            if poll_client is not None:
                try:
                    await poll_client.aclose()
                except Exception:
                    pass
            worker.cancel()
            rem_worker.cancel()
            await asyncio.gather(worker, rem_worker, return_exceptions=True)
