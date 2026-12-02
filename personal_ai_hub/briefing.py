"""800-token capped session briefing and owner-local cross-project search."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import auth_policy, store
from .git_inspector import inspect_git_repo
from .privacy import PrivacyGatekeeper, estimate_tokens, truncate_to_budget

# Layer budgets summing strictly to <= 800 tokens
L1_GLOBAL_BUDGET = 120
L2_STATE_BUDGET = 260
L3_GIT_AND_TODO_BUDGET = 210
L4_QUERY_BUDGET = 150
HARD_TOTAL_BUDGET = 800
MAX_TODOS_SHOWN = 3


def _short_line(text: str, max_chars: int = 80) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= max_chars else compact[: max_chars - 3] + "..."


def search_owner(
    home: Path,
    query: str,
    *,
    project: str | None = None,
    include_private: bool = False,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Owner-only CLI search supporting single project or cross-project (--all), preserving <3-char CJK matching."""
    q = store.bounded(query, "query", store.QUERY_MAX)
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("limit must be between 1 and 20")

    kind = "private" if include_private else "shared"
    if project and project != "all":
        proj = store.slug(project)
        if not include_private and limit <= store.RESULT_MAX:
            return [
                {**m, "project": proj, "store": "shared"}
                for m in store.search_shared(home, proj, q, limit=limit)
            ]
        candidates = store.list_notes(home, kind, proj)
    else:
        candidates = store.list_notes(home, kind)

    terms = list({t.lower(): t for t in store.TOKEN.findall(q)}.values())[:8]
    q_low = q.lower()
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for row in candidates:
        hay_title = row["title"].lower()
        hay_body = row["body"].lower()
        hits = sum(1 for t in terms if t.lower() in hay_title or t.lower() in hay_body)
        exact = 1 if (q_low in hay_title or q_low in hay_body) else 0
        if hits > 0 or exact > 0:
            scored.append((hits * 2 + exact, row["created_at"], row))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    results: list[dict[str, Any]] = []
    for _, _, row in scored[:limit]:
        results.append(
            {
                "id": row["id"],
                "project": row["project"],
                "store": kind,
                "title": row["title"],
                "excerpt": store._excerpt(row["body"], q, terms),
                "truncated": len(row["body"]) > store.EXCERPT_MAX,
                "source": row["source"],
                "created_at": row["created_at"],
            }
        )
    return results


def build_session_brief(
    home: Path,
    project: str,
    *,
    focus_query: str = "",
    for_web: bool = False,
    include_owner_inbox_titles: bool = False,
    include_global: bool = True,
) -> dict[str, Any]:
    """Build a strictly <=800-token project brief reading ONLY published shared notes (+ optional owner inbox titles)."""
    proj = store.slug(project)
    cfg = auth_policy.load_runtime_config(home) if (home / "config.toml").is_file() else auth_policy.RuntimeConfig()
    policy = auth_policy.get_project_policy(home, proj) if (home / "auth.sqlite3").is_file() else {"repo_path": "", "redact_aliases": {}}
    if not policy.get("repo_path") and cfg.sources.projects.get(proj):
        policy = {**policy, "repo_path": cfg.sources.projects[proj]}
    gatekeeper = PrivacyGatekeeper(
        redact_home_path=cfg.privacy.redact_home_path,
        global_aliases=cfg.privacy.global_aliases,
    )
    aliases = policy.get("redact_aliases", {})
    max_total = min(HARD_TOTAL_BUDGET, cfg.brief.max_total_tokens)
    max_shown = max(1, min(MAX_TODOS_SHOWN, cfg.brief.max_pending_shown))

    # L1: Global published profile notes (project == 'global' in shared.sqlite3 only)
    global_shared = store.list_notes(home, "shared", "global") if include_global and proj != "global" else []
    l1_text = ""
    if global_shared:
        lines = [f"- {_short_line(n['title'], 40)}: {_short_line(n['body'], 120)}" for n in global_shared[-3:]]
        l1_raw = gatekeeper.sanitize("\n".join(lines), aliases).text
        l1_text = truncate_to_budget(f"【全局偏好】\n{l1_raw}", L1_GLOBAL_BUDGET)

    # L2: Project published notes in shared.sqlite3 (never private.sqlite3)
    proj_shared = store.list_notes(home, "shared", proj)
    todo_notes = [n for n in proj_shared if n["source"].lower().startswith("todo") or "待办" in n["title"]]
    state_notes = [n for n in proj_shared if n not in todo_notes]

    if state_notes:
        s_lines = [
            f"- [{n['id'][:8]}] {_short_line(n['title'], 48)}: {_short_line(n['body'], 160)}"
            for n in state_notes[-4:]
        ]
        l2_raw = gatekeeper.sanitize("\n".join(s_lines), aliases).text
    else:
        l2_raw = "（当前项目暂无已发布的共享事实）"
    l2_text = truncate_to_budget(f"【项目已发布背景 (`{proj}`)】\n{l2_raw}", L2_STATE_BUDGET)

    # L3: Git status + top 3 pending items (remaining shown as count only!)
    git_snap = inspect_git_repo(policy.get("repo_path") or None)
    git_str = gatekeeper.sanitize(git_snap.format_compact(), aliases).text

    pending_entries: list[str] = [f"{_short_line(n['title'], 64)}" for n in reversed(todo_notes)]
    if include_owner_inbox_titles and (home / "inbox.sqlite3").is_file():
        inbox_for_proj = [p for p in store.proposals(home) if p["project"] == proj]
        for item in reversed(inbox_for_proj):
            pending_entries.append(f"[待审] {_short_line(item['title'], 60)}")

    shown_todos = pending_entries[:max_shown]
    rem_count = max(0, len(pending_entries) - len(shown_todos))
    todo_lines = [f"- {_short_line(gatekeeper.sanitize(t, aliases).text, 48)}" for t in shown_todos]
    if rem_count > 0:
        todo_lines.append(f"... 另有 {rem_count} 条待办未展开")

    todo_text = "【待办概览】\n" + "\n".join(todo_lines) + "\n" if todo_lines else ""
    git_budget = L3_GIT_AND_TODO_BUDGET - estimate_tokens(todo_text)
    l3_text = todo_text + truncate_to_budget(f"【本地仓库状态】\n{git_str}", git_budget)

    # L4: Optional keyword matches via store.search_shared (preserves 2-char Chinese search!)
    l4_text = ""
    clean_q = focus_query.strip()
    if clean_q:
        matches = store.search_shared(home, proj, clean_q[: store.QUERY_MAX], limit=2)
        if matches:
            m_lines = [
                f"- [{m['id'][:8]}] {_short_line(m['title'], 44)}: {_short_line(m['excerpt'], 140)}"
                for m in matches
            ]
            l4_raw = gatekeeper.sanitize("\n".join(m_lines), aliases).text
            l4_text = truncate_to_budget("【关联共享事实】\n" + l4_raw, L4_QUERY_BUDGET)

    # L5 (when cross-client memory / Obsidian is configured): recall USER.md + FACTS.md + Obsidian + recent session
    l5_text = ""
    if for_web and cfg.memory.enabled and auth_policy.resolve_memory_output_dir(cfg) is not None:
        from . import episodes, memory_consolidator, obsidian_index

        extra_parts: list[str] = []
        rec = memory_consolidator.recall_for_turn(home, clean_q or proj, project=proj, cfg=cfg)
        if rec["prompt"]:
            extra_parts.append(gatekeeper.sanitize(rec["prompt"], aliases).text)
        if clean_q and cfg.sources.obsidian_dirs:
            obs_hits = obsidian_index.search_obsidian(home, cfg.sources.obsidian_dirs, clean_q, limit=2)
            if obs_hits:
                o_lines = [f"- [{h['title']}] {_short_line(h['excerpt'], 120)}" for h in obs_hits]
                extra_parts.append("【Obsidian 关联笔记】\n" + gatekeeper.sanitize("\n".join(o_lines), aliases).text)
        recent = episodes.get_recent_sessions(home, limit=1, turns_per_session=2, auto_sync=True)
        if recent and recent[0].get("recent_turns"):
            last_u = next(
                (t["text"] for t in reversed(recent[0]["recent_turns"]) if t["role"] == "user"),
                recent[0]["recent_turns"][-1]["text"],
            )
            extra_parts.append(
                f"【最近跨端动态 ({recent[0]['source']})】\n- {_short_line(gatekeeper.sanitize(last_u, aliases).text, 140)}"
            )
        if extra_parts:
            l5_text = truncate_to_budget("\n\n".join(extra_parts), 360)

    body_sections = "\n\n".join(sec for sec in (l5_text, l1_text, l2_text, l3_text, l4_text) if sec)
    if for_web:
        wrapper_prefix = f'<context project="{proj}">\n'
        wrapper_suffix = "\n</context>\n\n基于以上已发布的项目背景，请协助分析：\n"
        overhead = estimate_tokens(wrapper_prefix) + estimate_tokens(wrapper_suffix) + 4
        capped_inner = truncate_to_budget(body_sections, max(50, max_total - overhead))
        prompt_block = f"{wrapper_prefix}{capped_inner}{wrapper_suffix}"
    else:
        header = f"# 项目简报 (`{proj}`)\n\n"
        overhead = estimate_tokens(header) + 4
        capped_inner = truncate_to_budget(body_sections, max(50, max_total - overhead))
        prompt_block = f"{header}{capped_inner}"

    # Final hard ceiling guard
    if estimate_tokens(prompt_block) > max_total:
        prompt_block = truncate_to_budget(prompt_block, max_total)

    return {
        "project": proj,
        "prompt_block": prompt_block,
        "estimated_tokens": estimate_tokens(prompt_block),
        "shown_pending_count": len(shown_todos),
        "truncated_pending_count": rem_count,
    }
