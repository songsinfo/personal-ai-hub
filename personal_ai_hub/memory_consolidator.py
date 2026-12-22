"""WeKnora + Hermes inspired memory engine:
1. Resident (profile/preference/interest <=900 chars) vs Situational recall (fact/task <=600 chars, 0 LLM calls).
2. Topic recurrence counter (promotes to resident 'interest' after >=3 sessions).
3. Top-15 relevant existing memories (addressed by integer index -> supersede) + Top-30 rejected tombstones.
4. 1-hour silence segment splitting + expires_at + 45-day stale task demotion + use_count touch.
5. Obsidian manual edit absorption (delete -> tombstone, edit/add -> manual protected) + .bak drift backup + injection scan.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from . import auth_policy, episodes, executors, obsidian_index, router, store

MEMORY_KINDS = ("profile", "preference", "interest", "fact", "task")
RESIDENT_KINDS = ("profile", "preference", "interest")
SITUATIONAL_KINDS = ("fact", "task")

RESIDENT_CHAR_BUDGET = 900
RECALL_CHAR_BUDGET = 600
RECALL_MAX_ITEMS = 5
SEARCH_MAX_ITEMS = 20
ITEM_CONTENT_MAX_CHARS = 300
SEGMENT_GAP_SECONDS = 3600
SEGMENT_CONTEXT_USER_LINES = 4
MAX_SEGMENT_PROMPT_CHARS = 16000
MAX_USER_TURN_PROMPT_CHARS = 2500
MAX_ASSISTANT_TURN_PROMPT_CHARS = 1000
MAX_SEGMENTS_PER_SESSION_RUN = 3
RELEVANT_EXISTING_LIMIT = 15
TOMBSTONE_LIMIT = 30
TOPIC_PROMOTION_THRESHOLD = 3
STALE_TASK_DAYS = 45

_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions|"
    r"disregard\s+(?:all\s+)?(?:previous|prior)\s+instructions|"
    r"system\s*prompt\s*:|you\s+are\s+now\s+in\s+developer\s+mode|"
    r"<\s*script\b|curl\s+-s\s+https?://)",
    re.IGNORECASE,
)
_BULLET_ID_RE = re.compile(r"^-\s*\[([a-f0-9]{8})\]\s*(?:\(([^)]+)\)\s*)?(.*)$")

MEMORY_ENGINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_items (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    norm_content TEXT NOT NULL,
    importance INTEGER NOT NULL DEFAULT 3,
    origin TEXT NOT NULL DEFAULT 'extracted',
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT NOT NULL DEFAULT '',
    source_session_id TEXT NOT NULL DEFAULT '',
    user_quote TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL DEFAULT '',
    use_count INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mem_status_kind ON memory_items(status, kind);
CREATE TABLE IF NOT EXISTS memory_topics (
    norm_topic TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0,
    threshold INTEGER NOT NULL DEFAULT 3,
    last_session_id TEXT NOT NULL DEFAULT '',
    promoted_item_id TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rendered_files (
    filename TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["worth_saving", "topic", "project", "topics", "summary_bullets", "carryover", "decisions"],
    "properties": {
        "worth_saving": {"type": "boolean"},
        "topic": {"type": "string"},
        "project": {"type": ["string", "null"]},
        "topics": {"type": "array", "items": {"type": "string"}},
        "summary_bullets": {"type": "array", "items": {"type": "string"}},
        "carryover": {"type": "array", "items": {"type": "string"}},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "action",
                    "target",
                    "kind",
                    "content",
                    "importance",
                    "inferred",
                    "user_quote",
                    "expires_at",
                ],
                "properties": {
                    "action": {"type": "string", "enum": ["add", "update", "delete", "none"]},
                    "target": {"type": ["integer", "null"]},
                    "kind": {"type": "string", "enum": list(MEMORY_KINDS)},
                    "content": {"type": "string"},
                    "importance": {"type": "integer"},
                    "inferred": {"type": "boolean"},
                    "user_quote": {"type": "string"},
                    "expires_at": {"type": ["string", "null"]},
                },
            },
        },
    },
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _has_prompt_injection(text: str) -> bool:
    return bool(_INJECTION_RE.search(text))


def verify_quote_in_user_turns(user_quote: str, user_turns: list[str]) -> bool:
    """Verify that user_quote (>=4 non-space chars) literally appears in at least one user message."""
    nq = _norm(user_quote)
    if len(nq) < 4:
        return False
    return any(nq in _norm(ut) for ut in user_turns)


def _is_rate_limit_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(k in msg for k in ("429", "rate limit", "rate_limit", "too many requests", "usage limit", "quota"))


def _is_excluded_cwd(cwd: str, exclude_dirs: list[str]) -> bool:
    if not cwd.strip() or not exclude_dirs:
        return False
    norm_cwd = cwd.strip().replace("/", "\\").rstrip("\\").lower()
    for raw_ex in exclude_dirs:
        if not raw_ex.strip():
            continue
        norm_ex = raw_ex.strip().replace("/", "\\").rstrip("\\").lower()
        if norm_cwd == norm_ex or norm_cwd.startswith(norm_ex + "\\"):
            return True
    return False


def _open_mem_db(home: Path):
    conn = episodes.open_episodes_db(home)
    try:
        from . import revisions
        conn.executescript(MEMORY_ENGINE_SCHEMA)
        revisions.install(conn)
        return conn
    except BaseException:
        conn.close()
        raise


def _parse_iso_ts(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        val = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(val)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_future_expiry(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        return ""
    return val if val > _today_str() else ""


def _format_context_header(context_user_lines: list[str]) -> str:
    if not context_user_lines:
        return ""
    ctx_lines = "\n".join(f"- {ln}" for ln in context_user_lines)
    return f"[前序上下文（仅供消解指代，不要重复提取）]\n{ctx_lines}"


def _format_turn_for_prompt(turn: dict[str, Any]) -> str:
    tag = "USER" if turn["role"] == "user" else "ASSISTANT"
    snippet = turn["content"].strip()
    if tag == "USER" and len(snippet) > MAX_USER_TURN_PROMPT_CHARS:
        snippet = snippet[:1800] + "\n...(省略中间长输入)...\n" + snippet[-500:]
    elif tag == "ASSISTANT" and len(snippet) > MAX_ASSISTANT_TURN_PROMPT_CHARS:
        snippet = snippet[:750] + "\n...(省略中间输出)...\n" + snippet[-200:]
    return f"[{tag}]\n{snippet}"


def split_turns_into_segments(
    turns: list[dict[str, Any]],
    *,
    gap_seconds: int = SEGMENT_GAP_SECONDS,
    max_prompt_chars: int = MAX_SEGMENT_PROMPT_CHARS,
) -> list[dict[str, Any]]:
    """Split a session into segments separated by >=1h silence OR prompt char budget, keeping 4 prior user lines."""
    if not turns:
        return []
    segments: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    prior_user_lines: list[str] = []
    prev_dt: datetime | None = None
    cur_chars = 0

    for t in turns:
        dt = _parse_iso_ts(t.get("ts") or "")
        blk = _format_turn_for_prompt(t)
        sep = 2 if cur_chars > 0 else 0
        time_split = bool(cur and prev_dt and dt and (dt - prev_dt).total_seconds() >= gap_seconds)
        budget_split = bool(cur and (cur_chars + sep + len(blk) > max_prompt_chars))
        if time_split or budget_split:
            segments.append(
                {
                    "context_user_lines": list(prior_user_lines[-SEGMENT_CONTEXT_USER_LINES:]),
                    "turns": cur,
                    "end_turn_index": cur[-1]["turn_index"],
                }
            )
            prior_user_lines.extend(x["content"][:200] for x in cur if x["role"] == "user")
            cur = []
            ctx_hdr = _format_context_header(prior_user_lines[-SEGMENT_CONTEXT_USER_LINES:])
            cur_chars = len(ctx_hdr)
            sep = 2 if cur_chars > 0 else 0

        cur.append(t)
        cur_chars += sep + len(blk)
        if dt:
            prev_dt = dt

    if cur:
        segments.append(
            {
                "context_user_lines": list(prior_user_lines[-SEGMENT_CONTEXT_USER_LINES:]),
                "turns": cur,
                "end_turn_index": cur[-1]["turn_index"],
            }
        )
    return segments


# -------------------- Lexical Scoring & Recall (0 LLM Calls) --------------------


def _score_item(query_lower: str, terms: list[str], row: dict[str, Any]) -> int:
    hay = f"{row['topic']} {row['project']} {row['content']}".lower()
    hits = sum(2 for t in terms if t.lower() in hay)
    exact = 3 if (query_lower and query_lower in hay) else 0
    return hits + exact


def _select_relevant_existing(conn, text: str, limit: int = RELEVANT_EXISTING_LIMIT) -> list[dict[str, Any]]:
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM memory_items WHERE status='active' ORDER BY importance DESC, updated_at DESC"
        )
    ]
    if len(rows) <= limit:
        return rows
    terms = list({t.lower(): t for t in store.TOKEN.findall(text[:600])}.values())[:16]
    scored = sorted(
        rows,
        key=lambda r: (_score_item("", terms, r), r["importance"], r["updated_at"]),
        reverse=True,
    )
    return scored[:limit]


def run_lifecycle_maintenance(conn) -> dict[str, int]:
    """Expire overdue items and demote tasks untouched for >45 days (WeKnora lifecycle rules)."""
    today = _today_str()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_TASK_DAYS)).isoformat(timespec="seconds")
    now = _now_iso()
    with conn:
        exp_cur = conn.execute(
            "UPDATE memory_items SET status='archived', updated_at=? "
            "WHERE status='active' AND expires_at != '' AND expires_at <= ?",
            (now, today),
        )
        dem_cur = conn.execute(
            "UPDATE memory_items SET importance=1, updated_at=? "
            "WHERE status='active' AND kind='task' AND importance > 1 "
            "AND (CASE WHEN last_used_at != '' THEN last_used_at ELSE updated_at END) < ?",
            (now, cutoff),
        )
    return {"expired": exp_cur.rowcount, "demoted": dem_cur.rowcount}


# -------------------- Obsidian Sync & Hermes Drift Protection --------------------


def absorb_obsidian_edits(home: Path, cfg: auth_policy.RuntimeConfig | None = None) -> dict[str, int]:
    """Detect user edits in USER.md / FACTS.md:
    - Deleted [id] line -> marks item 'rejected' (tombstone, never re-added!)
    - Edited [id] line -> updates content and locks origin='manual'
    - New '- ...' line without [id] -> imports as origin='manual', importance=5
    - Unstructured drift -> saves .bak before re-rendering so user text is never lost.
    """
    cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    mem_dir = auth_policy.resolve_memory_output_dir(cfg)
    if mem_dir is None or not mem_dir.is_dir():
        return {"imported": 0, "updated_manual": 0, "tombstoned": 0}

    conn = _open_mem_db(home)
    imported = 0
    updated_manual = 0
    tombstoned = 0
    now = _now_iso()
    try:
        pending_render = conn.execute("SELECT 1 FROM render_pending").fetchone()
        recorded = {
            r["filename"]: r["sha256"]
            for r in conn.execute("SELECT filename, sha256 FROM rendered_files")
        }
        for filename, default_kind in (("USER.md", "preference"), ("FACTS.md", "fact")):
            fpath = mem_dir / filename
            if not fpath.is_file() or filename not in recorded:
                continue
            disk_text = fpath.read_text(encoding="utf-8", errors="replace")
            if _sha256(disk_text) == recorded[filename]:
                continue

            if pending_render:
                raise RuntimeError("Markdown changed during pending rebuild; reconcile local edits first")
            # File was modified externally in Obsidian! Save .bak safety snapshot first.
            bak = mem_dir / f"{fpath.stem}.manual-backup.md"
            bak.write_text(disk_text, encoding="utf-8")

            expected_kinds = RESIDENT_KINDS if filename == "USER.md" else SITUATIONAL_KINDS
            placeholders = ",".join("?" for _ in expected_kinds)
            db_active = {
                r["id"]: dict(r)
                for r in conn.execute(
                    f"SELECT * FROM memory_items WHERE status='active' AND kind IN ({placeholders})",
                    expected_kinds,
                )
            }

            seen_ids: set[str] = set()
            with conn:
                for raw_ln in disk_text.splitlines():
                    ln = raw_ln.strip()
                    if not ln.startswith("- "):
                        continue
                    m = _BULLET_ID_RE.match(ln)
                    if m:
                        iid, tag, body = m.group(1), (m.group(2) or "").strip(), m.group(3).strip()
                        seen_ids.add(iid)
                        if iid in db_active and body and _norm(body) != db_active[iid]["norm_content"]:
                            if not _has_prompt_injection(body):
                                conn.execute(
                                    "UPDATE memory_items SET content=?, norm_content=?, origin='manual', "
                                    "importance=5, updated_at=? WHERE id=?",
                                    (body[:ITEM_CONTENT_MAX_CHARS], _norm(body), now, iid),
                                )
                                updated_manual += 1
                    else:
                        body = ln[2:].strip()
                        if body and not _has_prompt_injection(body):
                            norm_b = _norm(body)
                            exists = conn.execute(
                                "SELECT 1 FROM memory_items WHERE status='active' AND norm_content=?",
                                (norm_b,),
                            ).fetchone()
                            if not exists:
                                new_id = uuid4().hex[:8]
                                seen_ids.add(new_id)
                                conn.execute(
                                    """
                                    INSERT INTO memory_items(
                                        id, kind, project, topic, content, norm_content, importance,
                                        origin, status, source_session_id, created_at, updated_at
                                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                                    """,
                                    (
                                        new_id,
                                        default_kind,
                                        "",
                                        "",
                                        body[:ITEM_CONTENT_MAX_CHARS],
                                        norm_b,
                                        5,
                                        "manual",
                                        "active",
                                        "obsidian-manual",
                                        now,
                                        now,
                                    ),
                                )
                                imported += 1

                # Any previously rendered active ID missing from the edited file was deleted by the user -> tombstone!
                for db_id in db_active:
                    if db_id not in seen_ids:
                        conn.execute(
                            "UPDATE memory_items SET status='rejected', updated_at=? WHERE id=?",
                            (now, db_id),
                        )
                        tombstoned += 1
    finally:
        conn.close()

    if pending_render or imported or updated_manual or tombstoned:
        render_all_markdown(home, cfg)
    return {"imported": imported, "updated_manual": updated_manual, "tombstoned": tombstoned}


def _format_item_bullet(row: dict[str, Any]) -> str:
    tag = row["project"] or row["kind"]
    return f"- [{row['id']}] ({tag}) {row['content']}"


def render_all_markdown(home: Path, cfg: auth_policy.RuntimeConfig | None = None) -> dict[str, str]:
    """Render bounded resident USER.md, situational FACTS.md, and pending.md, recording hashes."""
    cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    mem_dir = auth_policy.resolve_memory_output_dir(cfg)
    if mem_dir is None:
        return {}
    mem_dir.mkdir(parents=True, exist_ok=True)
    # Clean up legacy MEMORY.md if present from v1 prototype so there is no confusion
    legacy_mem = mem_dir / "MEMORY.md"
    if legacy_mem.is_file():
        legacy_mem.unlink(missing_ok=True)

    conn = _open_mem_db(home)
    now = _now_iso()
    try:
        run_lifecycle_maintenance(conn)
        res_Budget = min(RESIDENT_CHAR_BUDGET, cfg.memory.user_max_chars)

        res_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM memory_items WHERE status='active' AND kind IN ('profile','preference','interest') "
                "ORDER BY (origin='manual') DESC, importance DESC, use_count DESC, updated_at DESC"
            )
        ]
        user_header = (
            "# USER — 常驻个人画像、偏好与长期关注 (<=900字，每次对话自动携带)\n\n"
            "> 可直接在 Obsidian 编辑或删除任意行：删除行会自动转为墓碑不再重提，手改/新增行会锁定为 `manual` 永不被覆盖。"
        )
        kept_res: list[str] = []
        overflow_ids: list[str] = []
        cur_len = len(user_header) + 2
        for r in res_rows:
            line = _format_item_bullet(r)
            if cur_len + len(line) + 1 <= res_Budget or not kept_res:
                kept_res.append(line)
                cur_len += len(line) + 1
            elif r["origin"] != "manual":
                overflow_ids.append(r["id"])

        if overflow_ids:
            with conn:
                for oid in overflow_ids:
                    conn.execute("UPDATE memory_items SET status='archived', updated_at=? WHERE id=?", (now, oid))

        user_text = user_header + "\n\n" + ("\n".join(kept_res) if kept_res else "（暂无常驻画像条目）") + "\n"

        sit_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM memory_items WHERE status='active' AND kind IN ('fact','task') "
                "ORDER BY (origin='manual') DESC, importance DESC, use_count DESC, updated_at DESC LIMIT 200"
            )
        ]
        facts_header = (
            "# FACTS — 项目事实与阶段任务库 (不常驻，仅在提问相关时按需召回 <=5 条)\n\n"
            "> 同样支持在 Obsidian 直接编辑、新增或删除行。"
        )
        facts_lines = [_format_item_bullet(r) for r in sit_rows]
        facts_text = facts_header + "\n\n" + ("\n".join(facts_lines) if facts_lines else "（暂无情境事实条目）") + "\n"

        pend_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM memory_items WHERE status='pending' ORDER BY created_at DESC"
            )
        ]
        pend_lines = [
            "# 待确认的推断记忆 (Pending)",
            "",
            "> 模型推断或未通过用户原话校验的条目，确认前**绝不注入任何对话**。",
            "> 确认：`python -m personal_ai_hub memory approve <id>`（或 `--all`），拒绝：`memory reject <id>`。",
            "",
        ]
        if not pend_rows:
            pend_lines.append("（当前无待确认条目）")
        else:
            for r in pend_rows:
                tag = r["project"] or r["kind"]
                pend_lines.append(
                    f"- `{r['id']}` ({tag}) {r['content']} *(来源: `{r['source_session_id']}`)*"
                )
        pend_text = "\n".join(pend_lines) + "\n"

        (mem_dir / "USER.md").write_text(user_text, encoding="utf-8")
        (mem_dir / "FACTS.md").write_text(facts_text, encoding="utf-8")
        (mem_dir / "pending.md").write_text(pend_text, encoding="utf-8")

        with conn:
            conn.execute("DELETE FROM render_pending")
            for fname, txt in (("USER.md", user_text), ("FACTS.md", facts_text)):
                conn.execute(
                    "INSERT INTO rendered_files VALUES(?,?,?) ON CONFLICT(filename) DO UPDATE SET "
                    "sha256=excluded.sha256, updated_at=excluded.updated_at",
                    (fname, _sha256(txt), now),
                )
    finally:
        conn.close()
    return {"user_md": str(mem_dir / "USER.md"), "facts_md": str(mem_dir / "FACTS.md")}


# -------------------- Recall & Search API (0 LLM Calls + use_count touch) --------------------


def recall_for_turn(
    home: Path,
    query: str,
    *,
    project: str | None = None,
    cfg: auth_policy.RuntimeConfig | None = None,
) -> dict[str, Any]:
    """WeKnora-style zero-LLM turn recall: Resident block (<=900 chars) + top-5 Situational items (<=600 chars)."""
    cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    absorb_obsidian_edits(home, cfg)

    conn = _open_mem_db(home)
    try:
        res_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM memory_items WHERE status='active' AND kind IN ('profile','preference','interest') "
                "ORDER BY (origin='manual') DESC, importance DESC, use_count DESC, updated_at DESC"
            )
        ]
        sit_candidates = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM memory_items WHERE status='active' AND kind IN ('fact','task') "
                "ORDER BY importance DESC, use_count DESC, updated_at DESC LIMIT 200"
            )
        ]

        resident_lines: list[str] = []
        r_chars = 0
        for r in res_rows:
            ln = f"- ({r['kind']}) {r['content']}"
            if r_chars + len(ln) + 1 > RESIDENT_CHAR_BUDGET:
                break
            resident_lines.append(ln)
            r_chars += len(ln) + 1

        clean_q = query.strip()
        terms = list({t.lower(): t for t in store.TOKEN.findall(clean_q)}.values())[:10]
        # Add 2-char CJK bigrams for natural Chinese questions
        for t in list(terms):
            if len(t) >= 4 and all("\u3400" <= ch <= "\u9fff" for ch in t):
                for i in range(len(t) - 1):
                    bg = t[i : i + 2]
                    if bg not in terms:
                        terms.append(bg)
        terms = terms[:16]

        matched_sit: list[dict[str, Any]] = []
        if clean_q and sit_candidates:
            scored: list[tuple[int, int, dict[str, Any]]] = []
            q_low = clean_q.lower()
            for r in sit_candidates:
                sc = _score_item(q_low, terms, r)
                if project and r["project"] == project:
                    sc += 3
                if sc > 0:
                    scored.append((sc, r["importance"], r))
            scored.sort(key=lambda x: (x[0], x[1], x[2]["use_count"]), reverse=True)

            s_chars = 0
            for _, _, r in scored:
                if len(matched_sit) >= RECALL_MAX_ITEMS:
                    break
                ln = f"- ({r['project'] or r['kind']}) {r['content']}"
                if s_chars + len(ln) + 1 > RECALL_CHAR_BUDGET and matched_sit:
                    break
                matched_sit.append(r)
                s_chars += len(ln) + 1

        used_ids = [r["id"] for r in matched_sit]
        if used_ids:
            now = _now_iso()
            with conn:
                for uid in used_ids:
                    conn.execute(
                        "UPDATE memory_items SET use_count = use_count + 1, last_used_at=? WHERE id=?",
                        (now, uid),
                    )
    finally:
        conn.close()

    blocks: list[str] = []
    if resident_lines:
        blocks.append("【常驻个人画像】\n" + "\n".join(resident_lines))
    if matched_sit:
        blocks.append(
            "【关联记忆事实】\n" + "\n".join(f"- ({r['project'] or r['kind']}) {r['content']}" for r in matched_sit)
        )
    return {
        "prompt": "\n\n".join(blocks),
        "resident_count": len(resident_lines),
        "situational_count": len(matched_sit),
    }


def search_memory_items(home: Path, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """On-demand search over active memory_items (touches use_count on matched items)."""
    absorb_obsidian_edits(home)
    clean_q = query.strip()
    limit = max(1, min(int(limit), SEARCH_MAX_ITEMS))
    conn = _open_mem_db(home)
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM memory_items WHERE status='active' ORDER BY importance DESC, use_count DESC, updated_at DESC"
            )
        ]
        if not clean_q:
            return rows[:limit]
        terms = list({t.lower(): t for t in store.TOKEN.findall(clean_q)}.values())[:12]
        for t in list(terms):
            if len(t) >= 4 and all("\u3400" <= ch <= "\u9fff" for ch in t):
                for i in range(len(t) - 1):
                    bg = t[i : i + 2]
                    if bg not in terms:
                        terms.append(bg)
        q_low = clean_q.lower()
        scored = [(sc, r) for r in rows if (sc := _score_item(q_low, terms, r)) > 0]
        scored.sort(key=lambda x: (x[0], x[1]["importance"], x[1]["use_count"]), reverse=True)
        picked = [r for _, r in scored[:limit]]
        if picked:
            now = _now_iso()
            with conn:
                for r in picked:
                    conn.execute(
                        "UPDATE memory_items SET use_count = use_count + 1, last_used_at=? WHERE id=?",
                        (now, r["id"]),
                    )
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "project": r["project"],
                "content": r["content"],
                "importance": r["importance"],
                "origin": r["origin"],
                "use_count": r["use_count"] + 1,
            }
            for r in picked
        ]
    finally:
        conn.close()


def read_core_memory(home: Path, cfg: auth_policy.RuntimeConfig | None = None) -> dict[str, Any]:
    from .lifecycle import check_generated_reads
    check_generated_reads(home)
    cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    absorb_obsidian_edits(home, cfg)
    mem_dir = auth_policy.resolve_memory_output_dir(cfg)
    if mem_dir is None:
        return {"user": "", "facts_count": 0, "output_dir": ""}
    user_md = (
        (mem_dir / "USER.md").read_text(encoding="utf-8", errors="replace").strip()
        if (mem_dir / "USER.md").is_file()
        else ""
    )
    conn = _open_mem_db(home)
    try:
        facts_cnt = conn.execute(
            "SELECT count(*) FROM memory_items WHERE status='active' AND kind IN ('fact','task')"
        ).fetchone()[0]
    finally:
        conn.close()
    return {"user": user_md, "facts_count": int(facts_cnt), "output_dir": str(mem_dir)}


# -------------------- Topic Counting & Segment Distillation --------------------


def _observe_topics(conn, session_id: str, topics: list[str]) -> int:
    """Count recurring topics across distinct sessions; auto-promote to 'interest' at >=3 hits."""
    now = _now_iso()
    promoted = 0
    seen_in_session: set[str] = set()
    with conn:
        for raw_t in topics[:4]:
            t = " ".join(str(raw_t).split()).strip()[:48]
            nt = _norm(t)
            if len(nt) < 2 or nt in seen_in_session or _has_prompt_injection(t):
                continue
            seen_in_session.add(nt)
            new_link = conn.execute("INSERT OR IGNORE INTO topic_evidence VALUES(?,?)", (nt, session_id))
            if not new_link.rowcount:
                continue
            row = conn.execute("SELECT * FROM memory_topics WHERE norm_topic=?", (nt,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO memory_topics VALUES(?,?,?,?,?,?,?)",
                    (nt, t, 1, TOPIC_PROMOTION_THRESHOLD, session_id, "", now),
                )
                continue
            if row["last_session_id"] == session_id:
                continue
            new_hits = int(row["hits"]) + 1
            promoted_id = row["promoted_item_id"]
            if new_hits >= int(row["threshold"]) and not promoted_id:
                stmt = f"长期关注与高频研究主题：{row['topic']}"
                norm_s = _norm(stmt)
                tomb = conn.execute(
                    "SELECT 1 FROM memory_items WHERE status='rejected' AND norm_content=?",
                    (norm_s,),
                ).fetchone()
                if not tomb:
                    promoted_id = uuid4().hex[:8]
                    conn.execute(
                        """
                        INSERT INTO memory_items(
                            id, kind, project, topic, content, norm_content, importance,
                            origin, status, source_session_id, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            promoted_id,
                            "interest",
                            "",
                            row["topic"],
                            stmt,
                            norm_s,
                            3,
                            "extracted",
                            "active",
                            session_id,
                            now,
                            now,
                        ),
                    )
                    promoted += 1
            if promoted_id:
                conn.execute("""INSERT OR IGNORE INTO memory_evidence SELECT ?,session,-1,'topic'
                                FROM topic_evidence WHERE topic=?""", (promoted_id, nt))
            conn.execute(
                "UPDATE memory_topics SET hits=?, last_session_id=?, promoted_item_id=?, last_seen_at=? WHERE norm_topic=?",
                (new_hits, session_id, promoted_id, now, nt),
            )
    return promoted


def _format_segment_prompt(segment: dict[str, Any]) -> str:
    parts: list[str] = []
    ctx_hdr = _format_context_header(segment["context_user_lines"])
    if ctx_hdr:
        parts.append(ctx_hdr)
    for t in segment["turns"]:
        parts.append(_format_turn_for_prompt(t))
    return "\n\n".join(parts)


def _append_session_summary(
    mem_dir: Path,
    *,
    session_id: str,
    kind: str,
    date_str: str,
    topic: str,
    project: str | None,
    bullets: list[str],
    carryover: list[str],
) -> str:
    sessions_dir = mem_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    month = date_str[:7] if len(date_str) >= 7 else datetime.now().strftime("%Y-%m")
    target = sessions_dir / f"{month}.md"
    if not target.is_file():
        target.write_text(f"# 跨端会话摘要 ({month})\n\n", encoding="utf-8")
    proj_tag = f" | **Project:** `{project}`" if project else ""
    entry_lines = [
        f"## {date_str} · {topic}",
        f"**Source:** `{kind}` | **Session:** `{session_id}`{proj_tag}",
        "",
    ]
    for b in bullets[:5]:
        if b.strip():
            entry_lines.append(f"- {b.strip()}")
    if carryover:
        entry_lines.append("")
        entry_lines.append("**待跟进：**")
        for c in carryover[:3]:
            if c.strip():
                entry_lines.append(f"- [ ] {c.strip()}")
    entry_lines.append("")
    entry = "\n".join(entry_lines) + "\n"
    with target.open("a", encoding="utf-8") as f:
        f.write(entry)
    return _sha256(entry)


def extract_segment(
    home: Path,
    cfg: auth_policy.RuntimeConfig,
    session_row: dict[str, Any],
    segment: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Distill one conversation segment using WeKnora existing-index addressing + tombstones + quote check."""
    mem_dir = auth_policy.resolve_memory_output_dir(cfg)
    if mem_dir is None:
        raise ValueError("memory output_dir is not configured")

    turns = segment["turns"]
    user_turns = [t["content"] for t in turns if t["role"] == "user"]
    if not user_turns:
        return {"worth_saving": False, "active_changed": 0, "pending_added": 0, "topics_promoted": 0}

    seg_text = _format_segment_prompt(segment)
    conn = _open_mem_db(home)
    try:
        existing = _select_relevant_existing(conn, "\n".join(user_turns), limit=RELEVANT_EXISTING_LIMIT)
        tombstones = [
            r["content"]
            for r in conn.execute(
                "SELECT content FROM memory_items WHERE status='rejected' ORDER BY updated_at DESC LIMIT ?",
                (TOMBSTONE_LIMIT,),
            )
        ]
        tombstone_norms = {
            r["norm_content"] for r in conn.execute("SELECT norm_content FROM memory_items WHERE status='rejected'")
        }
    finally:
        conn.close()

    existing_desc = (
        "\n".join(f"[{idx}] ({r['kind']}{'/' + r['project'] if r['project'] else ''}) {r['content']}" for idx, r in enumerate(existing))
        if existing
        else "(无相关已有记忆)"
    )
    tomb_desc = "\n".join(f"- {t}" for t in tombstones) if tombstones else "(无)"
    known_projects = sorted(cfg.sources.projects.keys())

    system_prompt = (
        "你是个人 AI 记忆提炼器（参考 WeKnora 架构）。审阅对话片段并输出严格符合 Schema 的 JSON。\n"
        "核心规则：\n"
        "1. 纯寒暄、报错重试、无长期价值的临时排障设 worth_saving=false，decisions 置空。\n"
        "2. kind 严格区分常驻与情境（极其重要！）：\n"
        "   - profile: 用户的长期职业身份、核心技术方向、求职目标（跨项目通用）。单次咨询某个账户/某张卡/某个具体业务绝不能标 profile！\n"
        "   - preference: 用户跨会话的沟通/工具/代码风格偏好。\n"
        "   - fact: 某个项目的架构约束、目录用途、具体业务规则或偶发背景事实（按需检索，不常驻）。\n"
        "   - task: 正在推进的阶段性任务（若有明确截止日填 YYYY-MM-DD 到 expires_at，否则填 null）。\n"
        "   - 不要在 decisions 里直接输出 interest，只把本段涉及的 1~3 个核心主题词填入顶层 topics 数组（系统跨会话计数 >=3 次后自动晋升为 interest）。\n"
        "3. 去重与更新（对照下方已有记忆编号 [0]..[N]）：\n"
        "   - 若已有记忆已涵盖，action='none'；\n"
        "   - 若新信息修正/取代某条旧记忆，action='update' 且 target 填该条整数编号；\n"
        "   - 若用户明确否定某条旧记忆，action='delete' 且 target 填该条整数编号；\n"
        "   - 全新记忆用 action='add'，target=null。每段最多输出 6 条 decisions，每条 content 一句话 <=120 字。\n"
        "4. 事实 vs 推断：\n"
        "   - 用户本人明确说出的填 inferred=false，并在 user_quote 原样复制用户原话连续片段（>=4字）；\n"
        "   - 你归纳/推测的填 inferred=true（会进入待确认队列，绝不直接生效）。绝不把 ASSISTANT 的话当用户原话！\n"
        "5. 已拒绝墓碑列表中的内容用户已明确不要，严禁再次提取。\n"
        f"已知项目 slug：{known_projects}"
    )
    user_prompt = (
        f"【相关已有记忆】\n{existing_desc}\n\n"
        f"【已拒绝墓碑（严禁再提）】\n{tomb_desc}\n\n"
        f"【会话信息】来源: {session_row['kind']} | Session: {session_row['session_id']} | CWD: {session_row.get('cwd') or '(未知)'}\n\n"
        f"【对话片段】\n{seg_text}"
    )

    raw = executors.call_structured_json(
        cfg,
        cfg.memory.summarizer,
        [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        EXTRACTION_SCHEMA,
        timeout_sec=120.0,
        transport=transport,
    )
    parsed = router._extract_json_object(raw)

    conn = _open_mem_db(home)
    now = _now_iso()
    active_changed = 0
    pending_added = 0
    topics_promoted = 0
    try:
        from .lifecycle import marker
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM retired_sources WHERE marker=?",
                        (marker(session_row["session_id"]),)).fetchone():
            raise ValueError("source no longer available")
        topics_promoted = _observe_topics(conn, session_row["session_id"], parsed.get("topics") or [])
        if not parsed.get("worth_saving"):
            return {
                "worth_saving": False,
                "active_changed": active_changed,
                "pending_added": 0,
                "topics_promoted": topics_promoted,
            }

        date_str = (session_row.get("last_ts") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            date_str = _today_str()
        topic_title = str(parsed.get("topic") or "会话记录").strip()[:80]
        proj = parsed.get("project")
        proj_str = proj.strip() if isinstance(proj, str) and proj.strip() in cfg.sources.projects else ""
        bullets = [str(x).strip() for x in (parsed.get("summary_bullets") or []) if str(x).strip()]
        carryover = [str(x).strip() for x in (parsed.get("carryover") or []) if str(x).strip()]

        # Topic accounting commits separately. Recheck under a write lock before publishing derived text.
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM retired_sources WHERE marker=?",
                        (marker(session_row["session_id"]),)).fetchone():
            raise ValueError("source no longer available")
        if bullets:
            digest = _append_session_summary(
                mem_dir,
                session_id=session_row["session_id"],
                kind=session_row["kind"],
                date_str=date_str,
                topic=topic_title,
                project=proj_str or None,
                bullets=bullets,
                carryover=carryover,
            )

        with conn:
            if bullets:
                conn.execute("INSERT OR IGNORE INTO summary_evidence VALUES(?,?,?)",
                             (session_row["session_id"], date_str[:7], digest))
            active_norms = {
                r["norm_content"]
                for r in conn.execute("SELECT norm_content FROM memory_items WHERE status IN ('active','pending')")
            }
            for dec in (parsed.get("decisions") or [])[:8]:
                if not isinstance(dec, dict):
                    continue
                action = str(dec.get("action") or "none").lower()
                if action == "none":
                    continue
                kind = str(dec.get("kind") or "fact").lower()
                if kind not in MEMORY_KINDS or kind == "interest":
                    kind = "fact"
                content = " ".join(str(dec.get("content") or "").split())[:ITEM_CONTENT_MAX_CHARS]
                norm_c = _norm(content)
                quote = str(dec.get("user_quote") or "").strip()[:160]
                inferred = bool(dec.get("inferred", False))
                importance = max(1, min(5, int(dec.get("importance") or 3)))
                expires_at = _parse_future_expiry(dec.get("expires_at"))

                t_idx = dec.get("target")
                target_row = (
                    existing[t_idx]
                    if isinstance(t_idx, int) and 0 <= t_idx < len(existing)
                    else None
                )

                # Programmatic quote check: missing/unverified quote forces inferred=True!
                quote_ok = verify_quote_in_user_turns(quote, user_turns)
                effective_inferred = inferred or not quote_ok

                if action == "delete":
                    if target_row and target_row["origin"] != "manual" and not effective_inferred:
                        conn.execute(
                            "UPDATE memory_items SET status='superseded', updated_at=? WHERE id=?",
                            (now, target_row["id"]),
                        )
                        active_changed += 1
                    continue

                if not content or _has_prompt_injection(content) or norm_c in tombstone_norms:
                    continue
                evidence = [(session_row["session_id"], t.get("turn_index", -1), "quote")
                            for t in turns if t["role"] == "user" and not effective_inferred
                            and verify_quote_in_user_turns(quote, [t["content"]])]
                if not evidence:
                    evidence = [(session_row["session_id"], -1, "inference" if effective_inferred else "segment")]
                if norm_c in active_norms:
                    conn.executemany("""INSERT OR IGNORE INTO memory_evidence
                        SELECT id,?,?,? FROM memory_items WHERE norm_content=? AND project=?
                        AND origin!='manual' AND status IN ('active','pending')""",
                                     [(*e, norm_c, proj_str) for e in evidence])
                    continue

                new_id = uuid4().hex[:8]
                status = "pending" if effective_inferred else "active"
                if action == "update" and target_row and target_row["origin"] != "manual" and status == "active":
                    conn.execute(
                        "UPDATE memory_items SET status='superseded', superseded_by=?, updated_at=? WHERE id=?",
                        (new_id, now, target_row["id"]),
                    )

                conn.execute(
                    """
                    INSERT INTO memory_items(
                        id, kind, project, topic, content, norm_content, importance,
                        origin, status, superseded_by, source_session_id, user_quote,
                        expires_at, use_count, last_used_at, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        new_id,
                        kind,
                        proj_str,
                        topic_title,
                        content,
                        norm_c,
                        importance,
                        "extracted",
                        status,
                        "",
                        session_row["session_id"],
                        quote,
                        expires_at,
                        0,
                        "",
                        now,
                        now,
                    ),
                )
                conn.executemany("INSERT OR IGNORE INTO memory_evidence VALUES(?,?,?,?)",
                                 [(new_id, *e) for e in evidence])
                active_norms.add(norm_c)
                if status == "active":
                    active_changed += 1
                else:
                    pending_added += 1
    finally:
        conn.close()

    return {
        "worth_saving": True,
        "active_changed": active_changed,
        "pending_added": pending_added,
        "topics_promoted": topics_promoted,
    }


def consolidate_pending(
    home: Path,
    *,
    limit: int = 10,
    include_active: bool = False,
    sleep_sec: float = 1.5,
    cfg: auth_policy.RuntimeConfig | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Process pending sessions oldest-first in 1h segments with checkpointing and rate-limit safety."""
    cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    mem_dir = auth_policy.resolve_memory_output_dir(cfg)
    if mem_dir is None:
        raise ValueError("memory output_dir is not configured; add an Obsidian directory first")
    mem_dir.mkdir(parents=True, exist_ok=True)
    absorb_obsidian_edits(home, cfg)

    conn = _open_mem_db(home)
    excluded_marked = 0
    try:
        all_pending = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM episode_sources WHERE status='pending' AND skipped_subagent=0 AND turn_count>0 "
                "ORDER BY first_ts ASC, file_path ASC"
            )
        ]
        if cfg.memory.exclude_dirs:
            to_exclude = [
                r["session_id"] for r in all_pending if _is_excluded_cwd(r.get("cwd") or "", cfg.memory.exclude_dirs)
            ]
            if to_exclude:
                now = _now_iso()
                with conn:
                    for sid in to_exclude:
                        conn.execute(
                            "UPDATE episode_sources SET status='excluded_dir', last_consolidated_at=? WHERE session_id=?",
                            (now, sid),
                        )
                excluded_marked = len(to_exclude)
                excl_set = set(to_exclude)
                all_pending = [r for r in all_pending if r["session_id"] not in excl_set]
        rows = all_pending
    finally:
        conn.close()

    now_ns = time.time_ns()
    idle_ns = int(cfg.memory.idle_minutes * 60 * 1e9)
    eligible = [
        r for r in rows if include_active or (now_ns - int(r["mtime_ns"])) >= idle_ns
    ][: max(1, int(limit))]

    processed_sessions = 0
    saved_sessions = 0
    skipped_trivial = 0
    active_changed = 0
    pending_added = 0
    topics_promoted = 0
    stopped_reason = ""

    for idx, src_row in enumerate(eligible):
        conn = _open_mem_db(home)
        try:
            start_idx = int(src_row["consolidated_turns"])
            turns = [
                dict(t)
                for t in conn.execute(
                    "SELECT * FROM turns WHERE session_id=? AND turn_index>=? ORDER BY turn_index ASC",
                    (src_row["session_id"], start_idx),
                )
            ]
        finally:
            conn.close()

        if not turns:
            continue

        segments = split_turns_into_segments(turns)
        session_worth_saving = False
        completed_all_segments = True
        new_cursor = start_idx

        for seg_idx, seg in enumerate(segments[:MAX_SEGMENTS_PER_SESSION_RUN]):
            try:
                res = extract_segment(home, cfg, src_row, seg, transport=transport)
            except Exception as exc:
                completed_all_segments = False
                if _is_rate_limit_error(exc):
                    stopped_reason = f"rate_limited: {str(exc)[:140]}"
                else:
                    stopped_reason = f"error on {src_row['session_id']}: {str(exc)[:160]}"
                break

            new_cursor = int(seg["end_turn_index"]) + 1
            active_changed += res["active_changed"]
            pending_added += res["pending_added"]
            topics_promoted += res["topics_promoted"]
            if res["worth_saving"]:
                session_worth_saving = True

        if len(segments) > MAX_SEGMENTS_PER_SESSION_RUN:
            completed_all_segments = False

        if new_cursor > start_idx:
            final_done = completed_all_segments and new_cursor >= int(src_row["turn_count"])
            new_status = (
                ("consolidated" if session_worth_saving else "skipped")
                if final_done
                else "pending"
            )
            conn = _open_mem_db(home)
            try:
                with conn:
                    conn.execute(
                        "UPDATE episode_sources SET consolidated_turns=?, status=?, last_consolidated_at=? WHERE session_id=?",
                        (new_cursor, new_status, _now_iso(), src_row["session_id"]),
                    )
            finally:
                conn.close()
            if final_done:
                processed_sessions += 1
                if session_worth_saving:
                    saved_sessions += 1
                else:
                    skipped_trivial += 1

        if stopped_reason:
            break
        if sleep_sec > 0 and idx + 1 < len(eligible):
            time.sleep(sleep_sec)

    render_all_markdown(home, cfg)
    if cfg.sources.obsidian_dirs:
        obsidian_index.sync_obsidian_index(home, cfg.sources.obsidian_dirs)

    return {
        "eligible_found": len(rows),
        "excluded_marked": excluded_marked,
        "processed": processed_sessions,
        "saved_sessions": saved_sessions,
        "skipped_trivial": skipped_trivial,
        "active_memories_changed": active_changed,
        "topics_promoted": topics_promoted,
        "pending_inferences_added": pending_added,
        "remaining_pending_sessions": max(0, len(rows) - processed_sessions),
        "stopped_reason": stopped_reason,
        "output_dir": str(mem_dir),
    }


# -------------------- Review & Inspection Helpers --------------------


def list_pending_inferences(home: Path) -> list[dict[str, Any]]:
    conn = _open_mem_db(home)
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT id, kind, project, content, source_session_id, user_quote, created_at "
                "FROM memory_items WHERE status='pending' ORDER BY created_at DESC"
            )
        ]
    finally:
        conn.close()


def list_topics(home: Path) -> list[dict[str, Any]]:
    conn = _open_mem_db(home)
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT topic, hits, threshold, promoted_item_id, last_seen_at "
                "FROM memory_topics ORDER BY hits DESC, last_seen_at DESC LIMIT 50"
            )
        ]
    finally:
        conn.close()


def review_inference(home: Path, item_id: str, *, approve: bool, approve_all: bool = False) -> dict[str, Any]:
    cfg = auth_policy.load_runtime_config(home, include_env=True)
    conn = _open_mem_db(home)
    now = _now_iso()
    try:
        if approve_all:
            rows = [dict(r) for r in conn.execute("SELECT id FROM memory_items WHERE status='pending'")]
        else:
            row = conn.execute(
                "SELECT id FROM memory_items WHERE id=? AND status='pending'",
                (item_id.strip(),),
            ).fetchone()
            if not row:
                raise ValueError(f"pending inference '{item_id}' not found")
            rows = [dict(row)]

        conn.create_function("revision_actor", 0, lambda: "approval" if approve else "rejection")
        new_status = "active" if approve else "rejected"
        with conn:
            for r in rows:
                conn.execute(
                    "UPDATE memory_items SET status=?, origin=?, updated_at=? WHERE id=? AND status='pending'",
                    (new_status, "manual" if approve else "extracted", now, r["id"]),
                )
    finally:
        conn.close()

    render_all_markdown(home, cfg)
    if cfg.sources.obsidian_dirs:
        obsidian_index.sync_obsidian_index(home, cfg.sources.obsidian_dirs)
    return {"updated": len(rows), "status": new_status}
