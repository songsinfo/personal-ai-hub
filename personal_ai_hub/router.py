"""Lightweight LLM router that selects target agent, project, and minimal context."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import httpx

from . import auth_policy, episodes, executors, memory_consolidator, obsidian_index, query_logger, store
from .git_inspector import inspect_git_repo
from .handoff import allocate
from .privacy import PrivacyGatekeeper, estimate_tokens

ROUTABLE_AGENTS = ("deepseek", "openai", "claude-code", "antigravity", "codex")
ROUTABLE_MODES = ("chat", "repo_read", "repo_write")
ROUTER_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["agent", "project", "need_obsidian", "need_memory", "context_query", "mode", "reason"],
    "properties": {
        "agent": {"type": "string", "enum": list(ROUTABLE_AGENTS)},
        "project": {"type": ["string", "null"]},
        "need_obsidian": {"type": "boolean"},
        "need_memory": {"type": "boolean"},
        "context_query": {"type": "string"},
        "mode": {"type": "string", "enum": list(ROUTABLE_MODES)},
        "reason": {"type": "string"},
    },
}

_SENSITIVE_TOPIC_RE = re.compile(
    r"(?:投资|股票|持仓|基金|理财|银行卡|信用卡|账户余额|密码|密钥|工资|薪资|报税|劳动法|仲裁|离职赔偿|合同纠纷|身份证|护照|病历|体检|诊断|保号|esim)",
    re.IGNORECASE,
)


def is_sensitive_question(question: str) -> bool:
    """Detect high-sensitivity personal domains (finance, legal, credentials, health, identity)."""
    return bool(_SENSITIVE_TOPIC_RE.search(question or ""))

_OVERRIDE_ALIASES = {
    "deepseek": "deepseek",
    "ds": "deepseek",
    "openai": "openai",
    "gpt": "openai",
    "claude": "claude-code",
    "claude-code": "claude-code",
    "cc": "claude-code",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "codex": "codex",
    "cx": "codex",
}
_OVERRIDE_RE = re.compile(r"^@([a-zA-Z0-9_-]+)\s+(.*)$", re.DOTALL)


def parse_explicit_override(question: str) -> tuple[str | None, str]:
    """Detect optional leading '@agent <question>' override."""
    text = question.strip()
    m = _OVERRIDE_RE.match(text)
    if not m:
        return None, text
    alias = m.group(1).lower()
    if alias not in _OVERRIDE_ALIASES:
        return None, text
    return _OVERRIDE_ALIASES[alias], m.group(2).strip()


def _known_projects(home: Path, cfg: auth_policy.RuntimeConfig) -> dict[str, dict[str, str]]:
    projects: dict[str, dict[str, str]] = {}
    for slug, path in cfg.sources.projects.items():
        projects[slug] = {"path": path, "note": cfg.sources.project_notes.get(slug, "")}
    if (home / "auth.sqlite3").is_file():
        for pol in auth_policy.list_project_policies(home):
            slug = pol["project"]
            projects.setdefault(slug, {"path": pol.get("repo_path", ""), "note": ""})
            if not projects[slug]["path"] and pol.get("repo_path"):
                projects[slug]["path"] = pol["repo_path"]
    return projects


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("router response does not contain a JSON object")
    obj = json.loads(cleaned[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("router response JSON is not an object")
    return obj


def _build_router_messages(
    question: str,
    projects: dict[str, dict[str, str]],
    *,
    has_obsidian: bool,
    forced_project: str | None,
) -> list[dict[str, str]]:
    proj_lines = [
        f"- {slug}: path={info['path'] or '(none)'}" + (f", note={info['note']}" if info["note"] else "")
        for slug, info in sorted(projects.items())
    ]
    proj_desc = "\n".join(proj_lines) if proj_lines else "(暂无已登记本地项目)"
    system = (
        "你是个人 AI 中枢的轻量路由器。根据用户问题，输出严格 JSON，决定派给哪个下游 Agent 及需要携带的最小上下文。\n"
        "可选 agent：\n"
        "- deepseek: 日常中文问答、概念解释、写作总结、轻量推理（最快最省成本）。\n"
        "- openai: 通用英文或综合问答、不需要读取本地代码库的任务。\n"
        "- claude-code: 需要读取本地代码仓库、排查代码 Bug、架构分析或代码修改方案的任务（通过 CC Switch 调用）。\n"
        "- codex: OpenAI 官方 Codex CLI（使用 ChatGPT 订阅账号），擅长代码审查、算法/工程问答、只读仓库分析，且自带官方 Notion MCP，适合查询 Notion。\n"
        "- antigravity: 复杂多步骤规划、跨工具方案设计、研究类任务，且自带官方 Notion MCP，适合复杂 Notion 检索与整理。\n"
        "Notion 路由规则：中枢本身不再直接查询 Notion；凡是涉及查询、检索或读取 Notion 页面/数据库/笔记的请求，直接路由给 codex 或 antigravity（优先 codex，复杂多步整理用 antigravity），不要派给 deepseek 或 openai。\n"
        "记忆裁剪规则：仅当问题涉及用户个人背景、偏好、历史决策、过往项目或“我之前……”时将 need_memory 设为 true；纯通用概念/技术问答或闲聊设为 false（最小化暴露个人记忆）。\n"
        "可选 mode：\n"
        "- chat: 纯文本问答，无需读本地代码。\n"
        "- repo_read: 需要读取本地项目代码分析。\n"
        "- repo_write: 用户明确要求修改代码或写文件（后端会转为只读方案+审批，不会直接改文件）。\n"
        f"已登记本地项目：\n{proj_desc}\n"
        f"本地 Obsidian 知识库可用：{'是' if has_obsidian else '否'}\n"
        '仅输出单个 JSON 对象，字段：{"agent": str, "project": str|null, "need_obsidian": bool, '
        '"need_memory": bool, "context_query": str, "mode": str, "reason": str}'
    )
    user_msg = question if not forced_project else f"[指定项目: {forced_project}]\n{question}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user_msg}]


def decide_route(
    home: Path,
    question: str,
    *,
    project: str | None = None,
    cfg: auth_policy.RuntimeConfig | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Select target agent, project, mode, and context query using override or lightweight LLM."""
    cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    projects = _known_projects(home, cfg)
    forced_project = store.slug(project) if project else None
    has_obsidian = bool(cfg.sources.obsidian_dirs)

    override_agent, clean_question = parse_explicit_override(question)
    if not clean_question:
        raise ValueError("question cannot be empty")
    sensitive = is_sensitive_question(clean_question)
    allowed_sensitive = [a for a in cfg.router.sensitive_allowed_agents if a in ROUTABLE_AGENTS]

    def _apply_sensitive_policy(chosen: str, reason: str) -> tuple[str, str]:
        if sensitive and allowed_sensitive and chosen not in allowed_sensitive:
            return allowed_sensitive[0], f"{reason}（敏感域策略限制为 {allowed_sensitive[0]}）"
        return chosen, reason

    if override_agent:
        repo_known = forced_project in projects and bool(projects[forced_project].get("path"))
        return {
            "agent": override_agent,
            "model": None,
            "project": forced_project,
            "need_obsidian": has_obsidian,
            "need_memory": True,
            "sensitive": sensitive,
            "context_query": clean_question[:80],
            "mode": "repo_read" if (override_agent in ("claude-code", "antigravity", "codex") and repo_known) else "chat",
            "reason": f"用户显式指定 @{override_agent}",
            "fallback": False,
            "question": clean_question,
        }

    # Fast-path: Notion queries go directly to codex (which has official Notion MCP)
    # without spending ~20-25s on an extra CLI router round-trip that triggers remote MCP timeouts.
    if "notion" in clean_question.lower():
        n_agent, n_reason = _apply_sensitive_policy(
            "codex", "命中 Notion 快速路由直达 codex（跳过路由模型以降低远程 MCP 延迟）"
        )
        return {
            "agent": n_agent,
            "model": None,
            "project": forced_project,
            "need_obsidian": False,
            "need_memory": False,
            "sensitive": sensitive,
            "context_query": clean_question[:80],
            "mode": "chat",
            "reason": n_reason[:160],
            "fallback": False,
            "question": clean_question,
        }

    cli_router = cfg.router.provider in ("codex", "antigravity", "claude-code")
    fallback_agent = cfg.router.fallback_agent if cfg.router.fallback_agent in ROUTABLE_AGENTS else "deepseek"
    if not cli_router and not cfg.router.api_key.strip() and cfg.router.provider != "ollama":
        fb_agent, fb_reason = _apply_sensitive_policy(
            fallback_agent, f"未配置路由模型 API Key，安全降级到 {fallback_agent}"
        )
        return {
            "agent": fb_agent,
            "model": None,
            "project": forced_project,
            "need_obsidian": has_obsidian,
            "need_memory": True,
            "sensitive": sensitive,
            "context_query": clean_question[:80],
            "mode": "chat",
            "reason": fb_reason,
            "fallback": True,
            "question": clean_question,
        }

    try:
        msgs = _build_router_messages(
            clean_question,
            projects,
            has_obsidian=has_obsidian,
            forced_project=forced_project,
        )
        raw = executors.call_structured_json(
            cfg,
            cfg.router.provider,
            msgs,
            ROUTER_JSON_SCHEMA,
            base_url=cfg.router.base_url if not cli_router else "",
            api_key=cfg.router.api_key if not cli_router else "",
            model=cfg.router.model if not cli_router else (cfg.router.model or ""),
            timeout_sec=max(45.0, cfg.router.timeout_sec) if cli_router else cfg.router.timeout_sec,
            transport=transport,
        )
        parsed = _extract_json_object(raw)
        agent = str(parsed.get("agent") or "").strip().lower()
        if agent not in ROUTABLE_AGENTS:
            raise ValueError(f"invalid routed agent: {agent!r}")
        mode = str(parsed.get("mode") or "chat").strip().lower()
        if mode not in ROUTABLE_MODES:
            mode = "chat"
        chosen_proj = forced_project
        if not chosen_proj:
            cand = parsed.get("project")
            if isinstance(cand, str) and cand.strip() in projects:
                chosen_proj = cand.strip()
        need_obsidian = bool(parsed.get("need_obsidian", False)) and has_obsidian
        need_memory = bool(parsed.get("need_memory", True))
        context_query = str(parsed.get("context_query") or "").strip()[:120]
        if need_obsidian and not context_query:
            context_query = clean_question[:80]
        reason = str(parsed.get("reason") or "轻量路由模型决策").strip()[:160]
        agent, reason = _apply_sensitive_policy(agent, reason)
        return {
            "agent": agent,
            "model": None,
            "project": chosen_proj,
            "need_obsidian": need_obsidian,
            "need_memory": need_memory,
            "sensitive": sensitive,
            "context_query": context_query,
            "mode": mode,
            "reason": reason[:160],
            "fallback": False,
            "question": clean_question,
        }
    except Exception as exc:
        fb_agent, fb_reason = _apply_sensitive_policy(
            fallback_agent, f"路由调用失败已安全降级到 {fallback_agent}: {str(exc)[:100]}"
        )
        return {
            "agent": fb_agent,
            "model": None,
            "project": forced_project,
            "need_obsidian": has_obsidian,
            "need_memory": True,
            "sensitive": sensitive,
            "context_query": clean_question[:80],
            "mode": "chat",
            "reason": fb_reason[:160],
            "fallback": True,
            "question": clean_question,
        }


def gather_context(
    home: Path,
    cfg: auth_policy.RuntimeConfig,
    decision: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Collect minimal read-only context from Obsidian, shared notes, and local Git status."""
    projects = _known_projects(home, cfg)
    project = decision.get("project")
    repo_path = projects[project]["path"] if (project and project in projects) else ""
    query = (decision.get("context_query") or decision.get("question") or "").strip()

    sections: dict[str, str] = {}
    obsidian_hits: list[dict[str, Any]] = []
    shared_hits: list[dict[str, Any]] = []

    if decision.get("need_memory", True):
        recall = memory_consolidator.recall_for_turn(home, query, project=project, cfg=cfg)
        if recall["prompt"]:
            sections["memory"] = "<ai_memory>\n" + recall["prompt"] + "\n</ai_memory>"

    if decision.get("need_obsidian") and cfg.sources.obsidian_dirs and query:
        obsidian_hits = obsidian_index.search_obsidian(home, cfg.sources.obsidian_dirs, query, limit=3)
        if obsidian_hits:
            lines = [f"- [{h['rel_path']}] {h['title']}: {h['excerpt']}" for h in obsidian_hits]
            sections["obsidian"] = "【Obsidian 知识库片段】\n" + "\n".join(lines)

    if project and (home / "shared.sqlite3").is_file() and query:
        try:
            shared_hits = store.search_shared(home, project, query[: store.QUERY_MAX], limit=2)
        except Exception:
            shared_hits = []
        if shared_hits:
            lines = [f"- [{h['id'][:8]}] {h['title']}: {h['excerpt']}" for h in shared_hits]
            sections["published"] = f"【项目已发布事实 ({project})】\n" + "\n".join(lines)

    if repo_path:
        snap = inspect_git_repo(repo_path)
        sections["git"] = f"【本地仓库状态 ({project})】\n{snap.format_compact()}"

    gatekeeper = PrivacyGatekeeper(redact_home_path=cfg.privacy.redact_home_path,
                                   global_aliases=cfg.privacy.global_aliases)
    budget = min(800, cfg.brief.max_total_tokens)
    code_task = bool(repo_path and (decision.get("mode") in ("repo_read", "repo_write")
                                  or re.search(r"git|branch|commit|分支|代码|仓库|提交", query, re.I)))
    order = ("git", "published", "memory", "obsidian") if code_task else ("memory", "obsidian", "published", "git")
    candidates = [(k, gatekeeper.sanitize(sections[k]).text) for k in order if k in sections]
    selected, omitted = allocate(candidates, budget)
    capped = "\n\n".join(selected.values())
    summary = {
        "budget": budget, "used_estimate": estimate_tokens(capped), "omitted": omitted,
        "incomplete": bool(omitted or (code_task and "git" not in selected)),
        "usage": {k: estimate_tokens(v) for k, v in selected.items()},
        "obsidian_hits": len(obsidian_hits),
        "obsidian_files": [h["rel_path"] for h in obsidian_hits],
        "shared_hits": len(shared_hits),
        "repo_path": repo_path,
    }
    return capped, summary


def _failover_candidates(cfg: auth_policy.RuntimeConfig, decision: dict[str, Any]) -> list[str]:
    """Return capability-compatible, privacy-compliant backup agents in priority order."""
    primary = decision["agent"]
    mode = decision.get("mode", "chat")
    if mode == "repo_write":
        return []
    q_low = (decision.get("question") or "").lower()
    if "notion" in q_low:
        pool: tuple[str, ...] = ("codex", "antigravity")
    elif mode == "repo_read" or decision.get("project"):
        pool = ("codex", "claude-code", "antigravity")
    else:
        pool = ("deepseek", "codex", "antigravity", "openai", "claude-code")

    allowed_sensitive = (
        {a for a in cfg.router.sensitive_allowed_agents if a in ROUTABLE_AGENTS}
        if (decision.get("sensitive") and cfg.router.sensitive_allowed_agents)
        else None
    )
    backups: list[str] = []
    for cand in pool:
        if cand == primary:
            continue
        if allowed_sensitive is not None and cand not in allowed_sensitive:
            continue
        if cand == "deepseek" and not cfg.providers.deepseek_api_key.strip():
            continue
        if cand == "openai" and not cfg.providers.openai_api_key.strip():
            continue
        backups.append(cand)
        if len(backups) >= 2:
            break
    return backups


def ask(
    home: Path,
    question: str,
    *,
    project: str | None = None,
    dry_run: bool = False,
    cfg: auth_policy.RuntimeConfig | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Unified personal assistant entry point: route -> gather minimal context -> execute (with failover)."""
    t0 = time.monotonic()
    cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    decision = decide_route(home, question, project=project, cfg=cfg, transport=transport)
    context_block, ctx_summary = gather_context(home, cfg, decision)
    result: dict[str, Any] = {
        "route": {k: v for k, v in decision.items() if k != "question"},
        "context": ctx_summary,
    }
    if dry_run:
        result["status"] = "dry_run"
        result["context_preview"] = context_block
        query_logger.log_query_event(
            home,
            surface="router",
            action="ask_dry_run",
            question=decision["question"],
            agent=decision["agent"],
            project=decision.get("project"),
            need_obsidian=decision.get("need_obsidian"),
            context_query=decision.get("context_query"),
            obsidian_hits=ctx_summary["obsidian_hits"],
            ms=int((time.monotonic() - t0) * 1000),
        )
        return result

    attempts = [decision["agent"], *_failover_candidates(cfg, decision)]
    failed_attempts: list[dict[str, str]] = []
    exec_out: dict[str, Any] | None = None
    last_exc: Exception | None = None

    for candidate in attempts:
        attempt_decision = dict(decision, agent=candidate)
        try:
            exec_out = executors.execute_routed_task(
                home,
                cfg,
                attempt_decision,
                decision["question"],
                context_block,
                repo_path=ctx_summary["repo_path"] or None,
                transport=transport,
            )
            decision["agent"] = candidate
            result["route"]["agent"] = candidate
            if failed_attempts:
                result["route"]["failover_from"] = failed_attempts
            break
        except Exception as exc:
            last_exc = exc
            failed_attempts.append({"agent": candidate, "error": str(exc)[:140]})

    if exec_out is None:
        query_logger.log_query_event(
            home,
            surface="router",
            action="ask",
            question=decision["question"],
            agent=decision["agent"],
            project=decision.get("project"),
            context_query=decision.get("context_query"),
            obsidian_hits=ctx_summary["obsidian_hits"],
            failed_attempts=failed_attempts,
            error=str(last_exc),
            ms=int((time.monotonic() - t0) * 1000),
        )
        assert last_exc is not None
        raise last_exc

    query_logger.log_query_event(
        home,
        surface="router",
        action="ask",
        question=decision["question"],
        agent=decision["agent"],
        mode=decision["mode"],
        project=decision.get("project"),
        need_obsidian=decision.get("need_obsidian"),
        context_query=decision.get("context_query"),
        obsidian_hits=ctx_summary["obsidian_hits"],
        obsidian_files=ctx_summary["obsidian_files"],
        failover_from=failed_attempts or None,
        ms=int((time.monotonic() - t0) * 1000),
    )
    result["status"] = "approval_required" if exec_out.get("approval_required") else "completed"
    raw_answer = str(exec_out.get("answer") or "")
    gatekeeper = PrivacyGatekeeper(
        redact_home_path=cfg.privacy.redact_home_path,
        global_aliases=cfg.privacy.global_aliases,
    )
    sanitized_answer = gatekeeper.sanitize(raw_answer).text if raw_answer else ""
    result["answer"] = sanitized_answer
    if "plans" in exec_out:
        result["plans"] = exec_out["plans"]
    if not exec_out.get("approval_required") and sanitized_answer.strip():
        try:
            ep_id = episodes.record_routed_episode(
                home,
                agent=decision["agent"],
                project=decision.get("project"),
                question=decision["question"],
                answer=sanitized_answer,
            )
            if ep_id:
                result["episode_session_id"] = ep_id
        except Exception:
            pass
    return result
