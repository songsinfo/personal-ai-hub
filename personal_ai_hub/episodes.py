"""Cross-client conversation episode collector (Antigravity, Claude Code, Codex) and FTS5 search."""

from __future__ import annotations

import collections
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import auth_policy, store
from .privacy import PrivacyGatekeeper

MAX_TURN_CHARS = 250_000
LEGACY_MAX_TURN_CHARS = 8000
SANITIZE_LOOKAHEAD_CHARS = 16_384
PARSER_VERSION = 3
SCHEMA_VERSION = 3
DEFAULT_TURN_READ_CHARS = 12_000
MAX_TURN_READ_CHARS = 32_000

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_STRIP_BLOCKS_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|system-reminder|ai_memory|"
    r"environment_context|permissions instructions|INSTRUCTIONS|subagent_notification)[^>]*>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|system-reminder|ai_memory|"
    r"environment_context|permissions instructions|INSTRUCTIONS|subagent_notification)>",
    re.DOTALL | re.IGNORECASE,
)

_CODEX_INJECTED_PREFIXES = (
    "<environment_context>",
    "# agents.md instructions",
    "<instructions>",
    "<permissions instructions>",
    "<subagent_notification>",
    "<user_instructions>",
)

EPISODES_SCHEMA = """
CREATE TABLE IF NOT EXISTS episode_sources (
    file_path TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    session_id TEXT UNIQUE NOT NULL,
    cwd TEXT NOT NULL DEFAULT '',
    first_ts TEXT NOT NULL DEFAULT '',
    last_ts TEXT NOT NULL DEFAULT '',
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    turn_count INTEGER NOT NULL DEFAULT 0,
    parse_errors INTEGER NOT NULL DEFAULT 0,
    skipped_subagent INTEGER NOT NULL DEFAULT 0,
    consolidated_turns INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    last_consolidated_at TEXT NOT NULL DEFAULT '',
    parser_version INTEGER NOT NULL DEFAULT 1,
    agy_pair_stamp TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sources_status ON episode_sources(status, first_ts);
CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts TEXT NOT NULL DEFAULT '',
    raw_chars INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, turn_index);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    content, tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS turns_add AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, content) VALUES(new.rowid, new.content);
END;
CREATE TRIGGER IF NOT EXISTS turns_delete AFTER DELETE ON turns BEGIN
    DELETE FROM turns_fts WHERE rowid=old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS turns_update AFTER UPDATE OF content ON turns
WHEN old.content IS NOT new.content BEGIN
    DELETE FROM turns_fts WHERE rowid=old.rowid;
    INSERT INTO turns_fts(rowid, content) VALUES(new.rowid, new.content);
END;
"""


def open_episodes_db(home: Path) -> sqlite3.Connection:
    home = auth_policy.ensure_outside_repo(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_path = home / "episodes.sqlite3"
    conn = sqlite3.connect(str(db_path), timeout=store.BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if cur_ver >= SCHEMA_VERSION:
        return conn

    with conn:
        mode = "wal" if store.supports_safe_wal(sqlite3.sqlite_version_info) else "delete"
        conn.execute(f"PRAGMA journal_mode={mode}")
        # executescript commits an existing transaction, so acquire the write lock inside the script.
        conn.executescript("BEGIN IMMEDIATE;\n" + EPISODES_SCHEMA)
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if cur_ver >= SCHEMA_VERSION:
            return conn
        src_cols = {r[1] for r in conn.execute("PRAGMA table_info(episode_sources)")}
        if "parser_version" not in src_cols:
            conn.execute("ALTER TABLE episode_sources ADD COLUMN parser_version INTEGER NOT NULL DEFAULT 1")
        if "agy_pair_stamp" not in src_cols:
            conn.execute("ALTER TABLE episode_sources ADD COLUMN agy_pair_stamp TEXT NOT NULL DEFAULT ''")
        if "raw_chars" not in {r[1] for r in conn.execute("PRAGMA table_info(turns)")}:
            # Upgrading a real pre-v2 legacy DB where MAX_TURN_CHARS was 8000
            conn.execute("ALTER TABLE turns ADD COLUMN raw_chars INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "UPDATE turns SET raw_chars = CASE WHEN length(content) >= ? THEN -1 ELSE length(content) END",
                (LEGACY_MAX_TURN_CHARS,),
            )
        elif cur_ver < 2:
            # One-time fixup for intermediate unversioned DBs where legacy sources still had parser_version < 2
            conn.execute(
                """
                UPDATE turns
                SET raw_chars = -1
                WHERE length(content) = ?
                  AND raw_chars IN (0, ?)
                  AND session_id IN (SELECT session_id FROM episode_sources WHERE parser_version < 2)
                """,
                (LEGACY_MAX_TURN_CHARS, LEGACY_MAX_TURN_CHARS),
            )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return conn


def _resolve_storage_meta(stored_chars: int, raw_chars_val: int | None) -> tuple[int | None, bool]:
    rc = int(raw_chars_val or 0)
    if rc < 0 or (rc == 0 and stored_chars >= LEGACY_MAX_TURN_CHARS):
        return None, True
    if rc == 0:
        return stored_chars, False
    orig = max(rc, stored_chars)
    return orig, orig > stored_chars


def _clean_dialog_message(raw: str, gatekeeper: PrivacyGatekeeper) -> tuple[str, int]:
    if not raw:
        return "", 0
    m = _USER_REQ_RE.search(raw)
    text = m.group(1) if m else raw
    text = _STRIP_BLOCKS_RE.sub("", text).replace("\x00", "").strip()
    if not text:
        return "", 0
    low = text.lower()
    if any(low.startswith(pref) for pref in _CODEX_INJECTED_PREFIXES):
        return "", 0
    orig_len = len(text)
    if orig_len > MAX_TURN_CHARS:
        # Bound CPU on multi-MB pastes; +16KB lookahead + unclosed PEM redaction in PrivacyGatekeeper prevents boundary leaks.
        sanitized = gatekeeper.sanitize(text[: MAX_TURN_CHARS + SANITIZE_LOOKAHEAD_CHARS]).text
        stored = sanitized[:MAX_TURN_CHARS]
        return stored, max(orig_len, len(stored) + 1)
    sanitized = gatekeeper.sanitize(text).text
    if len(sanitized) > MAX_TURN_CHARS:
        stored = sanitized[:MAX_TURN_CHARS]
        return stored, len(sanitized)
    return sanitized, len(sanitized)


def _clean_dialog_text(raw: str, gatekeeper: PrivacyGatekeeper) -> str:
    return _clean_dialog_message(raw, gatekeeper)[0]


def _iso_from_mtime(mtime_ns: int) -> str:
    return datetime.fromtimestamp(mtime_ns / 1e9, tz=timezone.utc).isoformat(timespec="seconds")


_AGY_WS_PATH_RE = re.compile(r"([A-Za-z]:(?:\\\\|/)[A-Za-z0-9_.\-]+(?:(?:\\\\|/)[A-Za-z0-9_.\-]+)?)")
_AGY_IGNORE_PREFIXES = ("c:\\users\\", "c:\\windows\\", "c:\\program", "d:\\py_env\\")


def parse_agy_transcript(path: Path, gatekeeper: PrivacyGatekeeper) -> tuple[str, str, list[dict[str, Any]], int, bool]:
    brain_id = path.parent.parent.parent.name
    session_id = f"agy:{brain_id}"
    turns: list[dict[str, Any]] = []
    ws_counts: collections.Counter[str] = collections.Counter()
    errors = 0
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if ":\\" in line or ":/" in line:
                for pm in _AGY_WS_PATH_RE.finditer(line):
                    norm_p = pm.group(1).replace("\\\\", "\\").replace("/", "\\")
                    low_p = norm_p.lower()
                    if low_p.startswith(_AGY_IGNORE_PREFIXES):
                        continue
                    parts = norm_p.split("\\")
                    ws_counts["\\".join(parts[:2])] += 1
            if (
                '"USER_INPUT"' not in line
                and '"PLANNER_RESPONSE"' not in line
                and '"USER_EXPLICIT"' not in line
            ):
                if not (line.startswith("{") and line.endswith("}")):
                    errors += 1
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                errors += 1
                continue
            if not isinstance(obj, dict):
                continue
            etype = obj.get("type")
            src = obj.get("source")
            role = ""
            if etype == "USER_INPUT" or src == "USER_EXPLICIT":
                role = "user"
            elif etype == "PLANNER_RESPONSE":
                role = "assistant"
            if not role:
                continue
            raw_content = obj.get("content")
            if not isinstance(raw_content, str):
                continue
            cleaned, raw_chars = _clean_dialog_message(raw_content, gatekeeper)
            if not cleaned:
                continue
            ts = str(obj.get("created_at") or "")
            turns.append({"role": role, "content": cleaned, "raw_chars": raw_chars, "ts": ts})
    cwd = ws_counts.most_common(1)[0][0] if ws_counts else ""
    return session_id, cwd, turns, errors, False


def parse_claude_session(path: Path, gatekeeper: PrivacyGatekeeper) -> tuple[str, str, list[dict[str, Any]], int, bool]:
    session_id = f"claude:{path.stem}"
    cwd = ""
    turns: list[dict[str, Any]] = []
    errors = 0
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                errors += 1
                continue
            if not isinstance(obj, dict):
                continue
            if not cwd and isinstance(obj.get("cwd"), str):
                cwd = obj["cwd"]
            etype = obj.get("type")
            if etype not in ("user", "assistant"):
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            content_field = msg.get("content")
            parts: list[str] = []
            if isinstance(content_field, str):
                parts.append(content_field)
            elif isinstance(content_field, list):
                for item in content_field:
                    if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                        parts.append(item["text"])
            cleaned, raw_chars = _clean_dialog_message("\n".join(parts), gatekeeper)
            if not cleaned:
                continue
            ts = str(obj.get("timestamp") or "")
            turns.append({"role": etype, "content": cleaned, "raw_chars": raw_chars, "ts": ts})
    return session_id, cwd, turns, errors, False


def parse_codex_session(path: Path, gatekeeper: PrivacyGatekeeper) -> tuple[str, str, list[dict[str, Any]], int, bool]:
    session_id = f"codex:{path.stem}"
    cwd = ""
    turns: list[dict[str, Any]] = []
    errors = 0
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                errors += 1
                continue
            if not isinstance(obj, dict):
                continue
            payload = obj.get("payload")
            if idx == 0 and obj.get("type") == "session_meta" and isinstance(payload, dict):
                if isinstance(payload.get("id"), str) and payload["id"]:
                    session_id = f"codex:{payload['id']}"
                if isinstance(payload.get("cwd"), str):
                    cwd = payload["cwd"]
                src = payload.get("source")
                if isinstance(src, dict) and "subagent" in src:
                    return session_id, cwd, [], errors, True
                continue
            if obj.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            if payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role not in ("user", "assistant"):
                continue
            parts: list[str] = []
            for item in payload.get("content") or []:
                if isinstance(item, dict) and item.get("type") in ("input_text", "output_text"):
                    txt = item.get("text")
                    if isinstance(txt, str):
                        trimmed = txt.strip()
                        if any(trimmed.lower().startswith(p) for p in _CODEX_INJECTED_PREFIXES):
                            continue
                        parts.append(txt)
            cleaned, raw_chars = _clean_dialog_message("\n".join(parts), gatekeeper)
            if not cleaned:
                continue
            ts = str(obj.get("timestamp") or "")
            turns.append({"role": role, "content": cleaned, "raw_chars": raw_chars, "ts": ts})
    return session_id, cwd, turns, errors, False


def discover_default_log_roots(user_home: Path | None = None) -> dict[str, Path]:
    uh = user_home or Path.home()
    return {
        "agy": uh / ".gemini" / "antigravity" / "brain",
        "claude": uh / ".claude" / "projects",
        "codex": uh / ".codex" / "sessions",
    }


def _iter_source_files(roots: dict[str, Path]) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    agy_root = roots.get("agy")
    if agy_root and agy_root.is_dir():
        for brain_dir in agy_root.iterdir():
            if not brain_dir.is_dir():
                continue
            logs_dir = brain_dir / ".system_generated" / "logs"
            full_p = logs_dir / "transcript_full.jsonl"
            compact_p = logs_dir / "transcript.jsonl"
            try:
                full_nonempty = full_p.is_file() and full_p.stat().st_size > 0
            except OSError:
                full_nonempty = False
            if full_nonempty:
                found.append(("agy", full_p))
            elif compact_p.is_file():
                found.append(("agy", compact_p))
    claude_root = roots.get("claude")
    if claude_root and claude_root.is_dir():
        for p in claude_root.rglob("*.jsonl"):
            if p.is_file():
                found.append(("claude", p))
    codex_root = roots.get("codex")
    if codex_root and codex_root.is_dir():
        for p in codex_root.rglob("*.jsonl"):
            if p.is_file():
                found.append(("codex", p))
    return found


def sync_episodes(
    home: Path,
    *,
    roots: dict[str, Path] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Incrementally harvest local Antigravity, Claude Code, and Codex logs into episodes.sqlite3."""
    eff_roots = roots if roots is not None else discover_default_log_roots()
    # Always strip API keys / bearer tokens from harvested logs before indexing or summarizing.
    gatekeeper = PrivacyGatekeeper(redact_home_path=False)
    parsers = {
        "agy": parse_agy_transcript,
        "claude": parse_claude_session,
        "codex": parse_codex_session,
    }

    conn = open_episodes_db(home)
    scanned = 0
    updated_sessions = 0
    skipped_subagents = 0
    total_parse_errors = 0
    try:
        existing_rows = [dict(r) for r in conn.execute("SELECT * FROM episode_sources")]
        by_path = {r["file_path"]: r for r in existing_rows}
        by_session = {r["session_id"]: r for r in existing_rows}
        for kind, fp in _iter_source_files(eff_roots):
            scanned += 1
            pstr = str(fp.resolve())
            try:
                st = fp.stat()
            except OSError:
                continue
            prev_by_path = by_path.get(pstr)
            pair_stamp = ""
            compact_stat = None
            if kind == "agy" and fp.name == "transcript_full.jsonl":
                compact_fallback = fp.with_name("transcript.jsonl")
                try:
                    compact_stat = compact_fallback.stat()
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                if compact_stat is not None:
                    pair_stamp = f"{st.st_mtime_ns}:{st.st_size}:{compact_stat.st_mtime_ns}:{compact_stat.st_size}"
                    prev_by_path = prev_by_path or by_path.get(str(compact_fallback.resolve()))
            if (
                not force
                and prev_by_path is not None
                and int(prev_by_path.get("parser_version", 1)) == PARSER_VERSION
                and prev_by_path["agy_pair_stamp"] == pair_stamp
                and (pair_stamp or (prev_by_path["mtime_ns"] == st.st_mtime_ns and prev_by_path["size"] == st.st_size))
            ):
                if prev_by_path["skipped_subagent"]:
                    skipped_subagents += 1
                continue

            parser_fn = parsers[kind]
            try:
                session_id, cwd, turns, parse_errors, is_subagent = parser_fn(fp, gatekeeper)
            except OSError:
                continue
            if compact_stat is not None:
                try:
                    compact_result = parser_fn(compact_fallback, gatekeeper)
                except OSError:
                    continue
                if len(compact_result[2]) > len(turns):
                    pstr = str(compact_fallback.resolve())
                    st = compact_stat
                    session_id, cwd, turns, parse_errors, is_subagent = compact_result
            total_parse_errors += parse_errors

            fallback_ts = _iso_from_mtime(st.st_mtime_ns)
            first_ts = next((t["ts"] for t in turns if t["ts"]), fallback_ts)
            last_ts = next((t["ts"] for t in reversed(turns) if t["ts"]), fallback_ts)

            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                live_rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM episode_sources WHERE session_id=? OR file_path=?",
                        (session_id, pstr),
                    )
                ]
                # Match by session_id first inside the write lock so concurrent consolidation cursors
                # are never rolled back and path migrations avoid UNIQUE(session_id) collisions.
                live_prev = next((r for r in live_rows if r["session_id"] == session_id), None) or (
                    live_rows[0] if live_rows else None
                )
                # Only guard cross-file migrations (live_prev['file_path'] != pstr) when the old file still exists
                # and holds more turns; clearing/shrinking the SAME source file updates the index immediately.
                if (
                    not is_subagent
                    and live_prev
                    and live_prev["file_path"] != pstr
                    and len(turns) < int(live_prev["turn_count"])
                    and Path(live_prev["file_path"]).is_file()
                ):
                    conn.rollback()
                    continue

                prev_consolidated = min(int(live_prev["consolidated_turns"]), len(turns)) if live_prev else 0
                if is_subagent:
                    skipped_subagents += 1
                    new_status = "subagent_skipped"
                elif not turns:
                    new_status = "empty"
                elif live_prev and live_prev["status"] == "excluded_dir":
                    new_status = "excluded_dir"
                elif len(turns) > prev_consolidated:
                    new_status = "pending"
                else:
                    new_status = live_prev["status"] if live_prev else "pending"
                last_cons_at = live_prev["last_consolidated_at"] if live_prev else ""
                if not cwd and live_prev and live_prev.get("cwd"):
                    cwd = live_prev["cwd"]

                conn.execute(
                    "DELETE FROM episode_sources WHERE (session_id=? AND file_path!=?) OR (file_path=? AND session_id!=?)",
                    (session_id, pstr, pstr, session_id),
                )
                conn.execute(
                    "DELETE FROM turns WHERE session_id=?",
                    (session_id,),
                )
                for idx, t in enumerate(turns):
                    tid = f"{session_id}:{idx}"
                    raw_chars = int(t.get("raw_chars") or len(t["content"]))
                    conn.execute(
                        "INSERT INTO turns(id, session_id, kind, turn_index, role, content, ts, raw_chars) VALUES(?,?,?,?,?,?,?,?)",
                        (tid, session_id, kind, idx, t["role"], t["content"], t["ts"] or fallback_ts, raw_chars),
                    )
                conn.execute(
                    """
                    INSERT INTO episode_sources(
                        file_path, kind, session_id, cwd, first_ts, last_ts,
                        mtime_ns, size, turn_count, parse_errors, skipped_subagent,
                        consolidated_turns, status, last_consolidated_at, parser_version, agy_pair_stamp
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        file_path=excluded.file_path,
                        kind=excluded.kind,
                        cwd=excluded.cwd,
                        first_ts=excluded.first_ts,
                        last_ts=excluded.last_ts,
                        mtime_ns=excluded.mtime_ns,
                        size=excluded.size,
                        turn_count=excluded.turn_count,
                        parse_errors=excluded.parse_errors,
                        skipped_subagent=excluded.skipped_subagent,
                        consolidated_turns=excluded.consolidated_turns,
                        status=excluded.status,
                        last_consolidated_at=excluded.last_consolidated_at,
                        parser_version=excluded.parser_version,
                        agy_pair_stamp=excluded.agy_pair_stamp
                    """,
                    (
                        pstr,
                        kind,
                        session_id,
                        cwd,
                        first_ts,
                        last_ts,
                        st.st_mtime_ns,
                        st.st_size,
                        len(turns),
                        parse_errors,
                        int(is_subagent),
                        prev_consolidated,
                        new_status,
                        last_cons_at,
                        PARSER_VERSION,
                        pair_stamp,
                    ),
                )
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            updated_row = {
                "file_path": pstr,
                "kind": kind,
                "session_id": session_id,
                "cwd": cwd,
                "first_ts": first_ts,
                "last_ts": last_ts,
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "turn_count": len(turns),
                "parse_errors": parse_errors,
                "skipped_subagent": int(is_subagent),
                "consolidated_turns": prev_consolidated,
                "status": new_status,
                "last_consolidated_at": last_cons_at,
                "parser_version": PARSER_VERSION,
                "agy_pair_stamp": pair_stamp,
            }
            if live_prev and live_prev["file_path"] != pstr:
                by_path.pop(live_prev["file_path"], None)
            by_path[pstr] = updated_row
            by_session[session_id] = updated_row
            updated_sessions += 1

        totals = get_episode_stats(home, conn=conn)
    finally:
        conn.close()

    return {
        "scanned_files": scanned,
        "updated_sessions": updated_sessions,
        "skipped_subagents": skipped_subagents,
        "new_parse_errors": total_parse_errors,
        **totals,
    }


def get_episode_stats(home: Path, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    own_conn = conn is None
    db = conn or open_episodes_db(home)
    try:
        by_kind = {
            r["kind"]: int(r["cnt"])
            for r in db.execute(
                "SELECT kind, count(*) AS cnt FROM episode_sources WHERE skipped_subagent=0 AND turn_count>0 GROUP BY kind"
            )
        }
        by_status = {
            r["status"]: int(r["cnt"])
            for r in db.execute("SELECT status, count(*) AS cnt FROM episode_sources GROUP BY status")
        }
        total_turns = db.execute("SELECT count(*) FROM turns").fetchone()[0]
        err_sum = db.execute("SELECT coalesce(sum(parse_errors), 0) FROM episode_sources").fetchone()[0]
    finally:
        if own_conn:
            db.close()
    return {
        "sessions_by_source": by_kind,
        "sessions_by_status": by_status,
        "total_turns": int(total_turns),
        "total_parse_errors": int(err_sum),
    }


def record_web_episode(home: Path, *, client: str, project: str, title: str, text: str) -> str:
    """Append a Chrome-archived ChatGPT/Gemini web snippet into episodes.sqlite3 for immediate cross-client search & consolidation."""
    from uuid import uuid4

    gatekeeper = PrivacyGatekeeper(redact_home_path=False)
    cleaned_title = _clean_dialog_text(title, gatekeeper)[:120] or "网页对话摘录"
    cleaned_body, raw_body_chars = _clean_dialog_message(text, gatekeeper)
    if not cleaned_body:
        return ""
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    now_ns = int(datetime.now(timezone.utc).timestamp() * 1e9)
    day_slug = now_iso[:10]
    session_id = f"web:{day_slug}:{project}"
    vpath = f"web://{client}/{project}/{day_slug}"

    conn = open_episodes_db(home)
    try:
        with conn:
            prev = conn.execute("SELECT * FROM episode_sources WHERE session_id=?", (session_id,)).fetchone()
            base_idx = int(prev["turn_count"]) if prev else 0
            u_tid = f"{session_id}:{base_idx}:{uuid4().hex[:6]}"
            a_tid = f"{session_id}:{base_idx + 1}:{uuid4().hex[:6]}"
            u_text = f"[{project}] {cleaned_title}"
            conn.execute(
                "INSERT INTO turns(id, session_id, kind, turn_index, role, content, ts, raw_chars) VALUES(?,?,?,?,?,?,?,?)",
                (u_tid, session_id, "web", base_idx, "user", u_text, now_iso, len(u_text)),
            )
            conn.execute(
                "INSERT INTO turns(id, session_id, kind, turn_index, role, content, ts, raw_chars) VALUES(?,?,?,?,?,?,?,?)",
                (a_tid, session_id, "web", base_idx + 1, "assistant", cleaned_body, now_iso, raw_body_chars),
            )
            new_count = base_idx + 2
            first_ts = prev["first_ts"] if prev else now_iso
            prev_cons = int(prev["consolidated_turns"]) if prev else 0
            conn.execute(
                """
                INSERT INTO episode_sources(
                    file_path, kind, session_id, cwd, first_ts, last_ts,
                    mtime_ns, size, turn_count, parse_errors, skipped_subagent,
                    consolidated_turns, status, last_consolidated_at, parser_version
                ) VALUES(?,?,?,?,?,?,?,?,?,0,0,?,'pending','',?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_ts=excluded.last_ts,
                    mtime_ns=excluded.mtime_ns,
                    size=size + excluded.size,
                    turn_count=excluded.turn_count,
                    status='pending',
                    parser_version=excluded.parser_version
                """,
                (vpath, "web", session_id, "", first_ts, now_iso, now_ns, len(cleaned_body), new_count, prev_cons, PARSER_VERSION),
            )
    finally:
        conn.close()
    return session_id


def record_routed_episode(
    home: Path,
    *,
    agent: str,
    project: str | None,
    question: str,
    answer: str,
) -> str:
    """Append a completed router.ask Q&A turn into episodes.sqlite3 for cross-client recall & consolidation."""
    from uuid import uuid4

    gatekeeper = PrivacyGatekeeper(redact_home_path=True)
    cleaned_q, raw_q_chars = _clean_dialog_message(question, gatekeeper)
    cleaned_a, raw_a_chars = _clean_dialog_message(answer, gatekeeper)
    if not cleaned_q or not cleaned_a:
        return ""
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    now_ns = int(datetime.now(timezone.utc).timestamp() * 1e9)
    day_slug = now_iso[:10]
    proj_slug = project or "general"
    session_id = f"hub:{day_slug}:{proj_slug}"
    vpath = f"hub://{proj_slug}/{day_slug}"

    conn = open_episodes_db(home)
    try:
        with conn:
            prev = conn.execute("SELECT * FROM episode_sources WHERE session_id=?", (session_id,)).fetchone()
            base_idx = int(prev["turn_count"]) if prev else 0
            u_tid = f"{session_id}:{base_idx}:{uuid4().hex[:6]}"
            a_tid = f"{session_id}:{base_idx + 1}:{uuid4().hex[:6]}"
            u_prefix = f"[{proj_slug}] "
            a_prefix = f"(@{agent}) "
            u_content = u_prefix + cleaned_q
            a_content = a_prefix + cleaned_a
            conn.execute(
                "INSERT INTO turns(id, session_id, kind, turn_index, role, content, ts, raw_chars) VALUES(?,?,?,?,?,?,?,?)",
                (u_tid, session_id, "hub", base_idx, "user", u_content, now_iso, len(u_prefix) + raw_q_chars),
            )
            conn.execute(
                "INSERT INTO turns(id, session_id, kind, turn_index, role, content, ts, raw_chars) VALUES(?,?,?,?,?,?,?,?)",
                (a_tid, session_id, "hub", base_idx + 1, "assistant", a_content, now_iso, len(a_prefix) + raw_a_chars),
            )
            new_count = base_idx + 2
            first_ts = prev["first_ts"] if prev else now_iso
            prev_cons = int(prev["consolidated_turns"]) if prev else 0
            conn.execute(
                """
                INSERT INTO episode_sources(
                    file_path, kind, session_id, cwd, first_ts, last_ts,
                    mtime_ns, size, turn_count, parse_errors, skipped_subagent,
                    consolidated_turns, status, last_consolidated_at, parser_version
                ) VALUES(?,?,?,?,?,?,?,?,?,0,0,?,'pending','',?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_ts=excluded.last_ts,
                    mtime_ns=excluded.mtime_ns,
                    size=size + excluded.size,
                    turn_count=excluded.turn_count,
                    status='pending',
                    parser_version=excluded.parser_version
                """,
                (
                    vpath,
                    "hub",
                    session_id,
                    "",
                    first_ts,
                    now_iso,
                    now_ns,
                    len(cleaned_q) + len(cleaned_a),
                    new_count,
                    prev_cons,
                    PARSER_VERSION,
                ),
            )
    finally:
        conn.close()
    return session_id


def search_sessions(
    home: Path,
    query: str,
    *,
    source: str | None = None,
    limit: int = 5,
    auto_sync: bool = False,
) -> list[dict[str, Any]]:
    """Search across harvested Antigravity, Claude Code, and Codex conversations."""
    clean_q = query.strip()[: store.QUERY_MAX]
    if not clean_q:
        return []
    limit = max(1, min(int(limit), 10))
    if auto_sync:
        sync_episodes(home)

    terms = list({t.lower(): t for t in store.TOKEN.findall(clean_q)}.values())[:8]
    long_terms = [t for t in terms if len(t) >= 3]
    short_terms = [t for t in terms if len(t) < 3]

    conditions: list[str] = []
    params: dict[str, Any] = {"query": clean_q, "limit": limit}

    if long_terms:
        conditions.append("t.rowid IN (SELECT rowid FROM turns_fts WHERE turns_fts MATCH :fts)")
        params["fts"] = " OR ".join(f'"{term}"' for term in long_terms)
    keys: list[str] = []
    for i, term in enumerate(terms):
        key = f"term{i}"
        keys.append(key)
        params[key] = term
        if term in short_terms:
            conditions.append(f"instr(lower(t.content), lower(:{key})) > 0")
    conditions.append("instr(lower(t.content), lower(:query)) > 0")
    score = " + ".join(f"(instr(lower(t.content), lower(:{k})) > 0)" for k in keys) or "1"

    src_filter = ""
    if source and source.strip():
        params["kind"] = source.strip().lower()
        src_filter = "AND t.kind = :kind"

    sql = f"""
        SELECT t.session_id, t.kind, t.turn_index, t.role, t.content, t.ts, t.raw_chars, s.cwd
        FROM turns t
        LEFT JOIN episode_sources s ON s.session_id = t.session_id
        WHERE ({" OR ".join(conditions)}) {src_filter}
        ORDER BY ({score}) DESC, (instr(lower(t.content), lower(:query)) > 0) DESC, t.ts DESC
        LIMIT :limit
    """
    conn = open_episodes_db(home)
    try:
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            bigrams: list[str] = []
            for t in terms:
                if len(t) >= 4 and all("\u3400" <= ch <= "\u9fff" for ch in t):
                    for idx in range(len(t) - 1):
                        bg = t[idx : idx + 2]
                        if bg not in bigrams:
                            bigrams.append(bg)
            bigrams = bigrams[:12]
            if bigrams:
                bg_params: dict[str, Any] = {"limit": limit}
                if src_filter:
                    bg_params["kind"] = params["kind"]
                bg_conds: list[str] = []
                for i, bg in enumerate(bigrams):
                    k = f"bg{i}"
                    bg_params[k] = bg
                    bg_conds.append(f"(instr(lower(t.content), lower(:{k})) > 0)")
                bg_sql = f"""
                    SELECT t.session_id, t.kind, t.turn_index, t.role, t.content, t.ts, t.raw_chars, s.cwd
                    FROM turns t
                    LEFT JOIN episode_sources s ON s.session_id = t.session_id
                    WHERE ({" OR ".join(bg_conds)}) {src_filter}
                    ORDER BY ({" + ".join(bg_conds)}) DESC, t.ts DESC
                    LIMIT :limit
                """
                rows = conn.execute(bg_sql, bg_params).fetchall()
                terms = bigrams
    finally:
        conn.close()

    return [
        {
            "session_id": r["session_id"],
            "source": r["kind"],
            "turn_index": int(r["turn_index"]),
            "role": r["role"],
            "cwd": r["cwd"] or "",
            "timestamp": r["ts"],
            "excerpt": store._excerpt(r["content"], clean_q, terms),
            "stored_chars": len(r["content"]),
            "truncated": len(r["content"]) > store.EXCERPT_MAX,
            "storage_truncated": _resolve_storage_meta(len(r["content"]), r["raw_chars"])[1],
        }
        for r in rows
    ]


def get_recent_sessions(
    home: Path,
    *,
    source: str | None = None,
    limit: int = 3,
    turns_per_session: int = 4,
    auto_sync: bool = True,
) -> list[dict[str, Any]]:
    """Return the most recently active cross-client sessions and their latest dialog turns (0 LLM calls)."""
    limit = max(1, min(int(limit), 10))
    turns_per_session = max(1, min(int(turns_per_session), 8))
    if auto_sync:
        sync_episodes(home)

    conn = open_episodes_db(home)
    try:
        params: list[Any] = []
        src_clause = ""
        if source and source.strip():
            src_clause = "AND kind = ?"
            params.append(source.strip().lower())
        params.append(limit)
        sessions = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT session_id, kind, cwd, first_ts, last_ts, mtime_ns, turn_count
                FROM episode_sources
                WHERE skipped_subagent=0 AND turn_count>0 {src_clause}
                ORDER BY mtime_ns DESC
                LIMIT ?
                """,
                params,
            )
        ]
        results: list[dict[str, Any]] = []
        for s in sessions:
            all_tail = [
                dict(t)
                for t in conn.execute(
                    """
                    SELECT turn_index, role, content, ts, raw_chars
                    FROM turns
                    WHERE session_id=?
                    ORDER BY turn_index DESC
                    LIMIT 24
                    """,
                    (s["session_id"],),
                )
            ]
            all_tail.reverse()
            # Collapse consecutive assistant progress messages to keep only the final reply per user turn
            collapsed: list[dict[str, Any]] = []
            for t in all_tail:
                if collapsed and collapsed[-1]["role"] == "assistant" and t["role"] == "assistant":
                    collapsed[-1] = t
                else:
                    collapsed.append(t)
            recent_turns = collapsed[-turns_per_session:]
            results.append(
                {
                    "session_id": s["session_id"],
                    "source": s["kind"],
                    "cwd": s["cwd"] or "",
                    "last_active": s["last_ts"],
                    "total_turns": int(s["turn_count"]),
                    "recent_turns": [
                        {
                            "turn_index": int(t["turn_index"]),
                            "role": t["role"],
                            "text": (
                                t["content"][:400] + "..."
                                if len(t["content"]) > 400
                                else t["content"]
                            ),
                            "stored_chars": len(t["content"]),
                            "truncated": len(t["content"]) > 400,
                            "storage_truncated": _resolve_storage_meta(len(t["content"]), t["raw_chars"])[1],
                            "timestamp": t["ts"],
                        }
                        for t in recent_turns
                    ],
                }
            )
        return results
    finally:
        conn.close()


def get_session_turns(
    home: Path,
    session_id: str,
    *,
    last_n: int = 4,
    turn_index: int | None = None,
    char_offset: int = 0,
    max_chars: int = DEFAULT_TURN_READ_CHARS,
    collapse_assistant: bool = True,
    auto_sync: bool = True,
) -> dict[str, Any]:
    """Read full or paginated dialog turns of a specific session with explicit storage vs pagination metadata."""
    sid = session_id.strip()
    if not sid:
        raise ValueError("session_id cannot be empty")
    last_n = max(1, min(int(last_n), 20))
    char_offset = max(0, int(char_offset))
    max_chars = max(200, min(int(max_chars), MAX_TURN_READ_CHARS))
    if auto_sync:
        sync_episodes(home)

    conn = open_episodes_db(home)
    try:
        src = conn.execute(
            "SELECT session_id, kind, cwd, first_ts, last_ts, turn_count FROM episode_sources WHERE session_id=?",
            (sid,),
        ).fetchone()
        if src is None:
            return {"session_id": sid, "found": False, "turns": []}

        total_turns = int(src["turn_count"])
        if turn_index is not None:
            t_idx = max(0, int(turn_index))
            if char_offset > 0:
                selected = [
                    dict(t)
                    for t in conn.execute(
                        "SELECT turn_index, role, content, ts, raw_chars FROM turns WHERE session_id=? AND turn_index=?",
                        (sid, t_idx),
                    )
                ]
            else:
                selected = [
                    dict(t)
                    for t in conn.execute(
                        """
                        SELECT turn_index, role, content, ts, raw_chars
                        FROM turns
                        WHERE session_id=? AND turn_index>=?
                        ORDER BY turn_index ASC
                        LIMIT ?
                        """,
                        (sid, t_idx, last_n),
                    )
                ]
        else:
            char_offset = 0
            fetch_limit = min(max(last_n * 6, 24), 120) if collapse_assistant else last_n
            tail = [
                dict(t)
                for t in conn.execute(
                    """
                    SELECT turn_index, role, content, ts, raw_chars
                    FROM turns
                    WHERE session_id=?
                    ORDER BY turn_index DESC
                    LIMIT ?
                    """,
                    (sid, fetch_limit),
                )
            ]
            tail.reverse()
            if collapse_assistant:
                collapsed: list[dict[str, Any]] = []
                for t in tail:
                    if collapsed and collapsed[-1]["role"] == "assistant" and t["role"] == "assistant":
                        collapsed[-1] = t
                    else:
                        collapsed.append(t)
                selected = collapsed[-last_n:]
            else:
                selected = tail[-last_n:]
    finally:
        conn.close()

    out_turns: list[dict[str, Any]] = []
    rem_budget = max_chars
    has_more_turns = False
    next_turn_index: int | None = None

    for i, t in enumerate(selected):
        t_idx = int(t["turn_index"])
        if rem_budget <= 0:
            has_more_turns = True
            next_turn_index = t_idx
            break
        content = t["content"]
        stored_chars = len(content)
        original_chars, storage_truncated = _resolve_storage_meta(stored_chars, t["raw_chars"])

        start = char_offset if i == 0 else 0
        chunk = content[start : start + rem_budget] if start < stored_chars else ""
        end = start + len(chunk)
        turn_has_more = end < stored_chars
        rem_budget -= len(chunk)

        out_turns.append(
            {
                "turn_index": t_idx,
                "role": t["role"],
                "content": chunk,
                "timestamp": t["ts"],
                "original_chars": original_chars,
                "stored_chars": stored_chars,
                "storage_truncated": storage_truncated,
                "char_offset": start,
                "returned_chars": len(chunk),
                "has_more": turn_has_more,
                "next_offset": end if turn_has_more else None,
            }
        )
        if turn_has_more:
            if i + 1 < len(selected):
                has_more_turns = True
                next_turn_index = int(selected[i + 1]["turn_index"])
            break

    if not has_more_turns and out_turns and turn_index is not None:
        last_returned_idx = out_turns[-1]["turn_index"]
        if not out_turns[-1]["has_more"] and last_returned_idx + 1 < total_turns:
            has_more_turns = True
            next_turn_index = last_returned_idx + 1

    return {
        "session_id": src["session_id"],
        "found": True,
        "source": src["kind"],
        "cwd": src["cwd"] or "",
        "last_active": src["last_ts"],
        "total_turns": total_turns,
        "turns": out_turns,
        "has_more_turns": has_more_turns,
        "next_turn_index": next_turn_index,
    }
