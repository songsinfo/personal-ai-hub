"""Cross-client conversation episode collector (Antigravity, Claude Code, Codex) and FTS5 search."""

from __future__ import annotations

import collections
import hashlib
import hmac
import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import auth_policy, store
from .privacy import PrivacyGatekeeper

MAX_TURN_CHARS = 250_000
LEGACY_MAX_TURN_CHARS = 8000
SANITIZE_LOOKAHEAD_CHARS = 16_384
PARSER_VERSION = 3
SCHEMA_VERSION = 4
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
CREATE TABLE IF NOT EXISTS index_state (
    id INTEGER PRIMARY KEY, generation INTEGER DEFAULT 0, cursor_key BLOB DEFAULT (randomblob(32)), indexed_at TEXT, warnings TEXT DEFAULT '[]'
);
INSERT OR IGNORE INTO index_state(id) VALUES(1);
CREATE TABLE IF NOT EXISTS read_cursors (
    path TEXT PRIMARY KEY, stamp TEXT NOT NULL, offset INTEGER NOT NULL,
    digest TEXT NOT NULL, session_id TEXT NOT NULL, version INTEGER NOT NULL, has_fallback INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS read_failures (
    path TEXT PRIMARY KEY, stamp TEXT NOT NULL, failures INTEGER NOT NULL
);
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
CREATE TRIGGER IF NOT EXISTS source_inserted AFTER INSERT ON episode_sources BEGIN
    UPDATE index_state SET generation=generation+1 WHERE id=1;
END;
CREATE TRIGGER IF NOT EXISTS source_updated AFTER UPDATE ON episode_sources BEGIN
    UPDATE index_state SET generation=generation+1 WHERE id=1;
END;
CREATE TRIGGER IF NOT EXISTS source_deleted AFTER DELETE ON episode_sources BEGIN
    UPDATE index_state SET generation=generation+1 WHERE id=1;
END;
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
    try:
        _upgrade_episodes_db(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _upgrade_episodes_db(conn: sqlite3.Connection) -> None:
    cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if cur_ver >= SCHEMA_VERSION:
        return

    with conn:
        mode = "wal" if store.supports_safe_wal(sqlite3.sqlite_version_info) else "delete"
        conn.execute(f"PRAGMA journal_mode={mode}")
        # executescript commits an existing transaction, so acquire the write lock inside the script.
        from . import lifecycle
        conn.executescript("BEGIN IMMEDIATE;\n" + EPISODES_SCHEMA + lifecycle.SCHEMA)
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if cur_ver >= SCHEMA_VERSION:
            return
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


def parse_claude_session(path: Path, gatekeeper: PrivacyGatekeeper, *, offset: int = 0) -> tuple[str, str, list[dict[str, Any]], int, bool]:
    session_id = f"claude:{path.stem}"
    cwd = ""
    turns: list[dict[str, Any]] = []
    errors = 0
    with path.open("rb") as stream:
        stream.seek(offset)
        f = (line.decode("utf-8", errors="replace") for line in stream if line.endswith(b"\n"))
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


def parse_codex_session(path: Path, gatekeeper: PrivacyGatekeeper, *, offset: int = 0) -> tuple[str, str, list[dict[str, Any]], int, bool]:
    session_id = f"codex:{path.stem}"
    cwd = ""
    turns: list[dict[str, Any]] = []
    errors = 0
    with path.open("rb") as stream:
        stream.seek(offset)
        f = (line.decode("utf-8", errors="replace") for line in stream if line.endswith(b"\n"))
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
            if not offset and idx == 0 and obj.get("type") == "session_meta" and isinstance(payload, dict):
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


@dataclass(frozen=True)
class SessionAdapter:
    kind: str
    discover: Callable[[Path], Iterator[Path]]
    parse: Callable[[Path, PrivacyGatekeeper], tuple[str, str, list[dict[str, Any]], int, bool]]
    resumable: bool
    version: int = PARSER_VERSION


def _json_logs(root: Path) -> Iterator[Path]:
    def fail(error):
        raise error

    for folder, _, files in os.walk(root, onerror=fail):
        for name in files:
            if name.lower().endswith(".jsonl"):
                yield Path(folder) / name


def _agy_logs(root: Path) -> Iterator[Path]:
    for brain in root.iterdir():
        logs = brain / ".system_generated" / "logs"
        full = logs / "transcript_full.jsonl"
        compact = logs / "transcript.jsonl"
        try:
            if full.is_file() and full.stat().st_size:
                yield full
            elif compact.is_file():
                yield compact
        except OSError:
            continue


def session_adapters() -> tuple[SessionAdapter, ...]:
    return (
        SessionAdapter("agy", _agy_logs, parse_agy_transcript, False),
        SessionAdapter("claude", _json_logs, parse_claude_session, True),
        SessionAdapter("codex", _json_logs, parse_codex_session, True),
    )


def _iter_source_files(roots: dict[str, Path], warnings: list[str]) -> Iterator[tuple[SessionAdapter, Path]]:
    for adapter in session_adapters():
        root = roots.get(adapter.kind)
        try:
            if root and not root.is_dir():
                warnings.append(f"{adapter.kind}: unavailable")
            elif root:
                for path in adapter.discover(root):
                    yield adapter, path
        except OSError:
            warnings.append(f"{adapter.kind}: discovery failed")


def _stamp(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def _read_boundary(path: Path, cursor: dict | None, st: os.stat_result):
    # A boundary sample cannot rule out edits in the middle of an earlier record.
    digest = hashlib.sha256()
    offset = 0
    checked = 0
    with path.open("rb") as stream:
        if cursor and st.st_ino and cursor["stamp"].split(":")[:2] == _stamp(st).split(":")[:2]:
            remaining = cursor["offset"]
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                digest.update(chunk)
                checked += len(chunk)
                remaining -= len(chunk)
            if not remaining and digest.hexdigest() == cursor["digest"]:
                offset = checked
            else:
                digest = hashlib.sha256()
                stream.seek(0)
        boundary = offset
        for line in stream:
            if line.endswith(b"\n"):
                digest.update(line)
                boundary += len(line)
    return offset, boundary, digest.hexdigest(), checked


def index_status(home: Path) -> dict[str, Any]:
    with closing(open_episodes_db(home)) as db:
        state = dict(db.execute("SELECT generation, indexed_at, warnings FROM index_state WHERE id=1").fetchone())
    state["warnings"] = json.loads(state["warnings"])
    state["freshness"] = "uninitialized"
    if state["indexed_at"]:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(state["indexed_at"])
        state["freshness"] = "stale" if age.total_seconds() > 60 else "recent"
        if state["warnings"]:
            state["freshness"] = "partial"
    return state


def ensure_index(home: Path, *, fresh: bool = False) -> dict[str, Any]:
    state = index_status(home)
    if not fresh and state["indexed_at"]:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(state["indexed_at"])
        if age.total_seconds() <= 60:
            return state
    result = sync_episodes(home)
    return {k: result[k] for k in state}


def sync_episodes(home: Path, *, roots: dict[str, Path] | None = None, force: bool = False,
                  confirmed_missing: str | None = None) -> dict[str, Any]:
    previous = index_status(home)
    # Keep the refresh lock separate so indexed reads and consolidation can continue.
    with closing(sqlite3.connect(home / "refresh.sqlite3", timeout=5)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            previous["warnings"].append("refresh busy")
            previous["freshness"] = "stale" if previous["indexed_at"] else "uninitialized"
            return {**get_episode_stats(home), **previous, "updated_sessions": 0, "scanned_files": 0,
                    "new_parse_errors": 0, "skipped_subagents": 0}
        current = index_status(home)
        if previous["indexed_at"] != current["indexed_at"] and roots is None and not force and not confirmed_missing:
            return {**get_episode_stats(home), **current, "updated_sessions": 0, "scanned_files": 0,
                    "new_parse_errors": 0, "skipped_subagents": 0}
        from . import lifecycle
        if roots is None:
            roots = discover_default_log_roots()
        result = _sync_episodes(home, roots=roots, force=force)
        result["unchecked"] = lifecycle.reconcile(home, roots, result["warnings"], confirmed_missing)
        result.update(get_episode_stats(home))
        with closing(open_episodes_db(home)) as db, db:
            db.execute("UPDATE index_state SET indexed_at=?, warnings=? WHERE id=1",
                       (datetime.now(timezone.utc).isoformat(), json.dumps(result["warnings"])))
        return {**result, **index_status(home)}


def _sync_episodes(
    home: Path,
    *,
    roots: dict[str, Path] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Incrementally harvest local Antigravity, Claude Code, and Codex logs into episodes.sqlite3."""
    from . import lifecycle
    eff_roots = roots if roots is not None else discover_default_log_roots()
    # Always strip API keys / bearer tokens from harvested logs before indexing or summarizing.
    gatekeeper = PrivacyGatekeeper(redact_home_path=False)

    from .memory_consolidator import _open_mem_db
    conn = _open_mem_db(home)
    scanned = 0
    updated_sessions = 0
    skipped_subagents = 0
    total_parse_errors = 0
    checked_bytes = parsed_bytes = 0
    warnings = []
    try:
        cursors = {r["path"]: dict(r) for r in conn.execute("SELECT * FROM read_cursors")}
        existing_rows = [dict(r) for r in conn.execute("SELECT * FROM episode_sources")]
        by_path = {r["file_path"]: r for r in existing_rows}
        by_session = {r["session_id"]: r for r in existing_rows}
        for adapter, fp in _iter_source_files(eff_roots, warnings):
            kind = adapter.kind
            scanned += 1
            try:
                pstr = str(fp.resolve())
                st = fp.stat()
            except OSError:
                warnings.append(f"{kind}: stat failed")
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
                    warnings.append("agy: compact stat failed")
                    continue
                if compact_stat is not None:
                    pair_stamp = f"{st.st_mtime_ns}:{st.st_size}:{compact_stat.st_mtime_ns}:{compact_stat.st_size}"
                    prev_by_path = prev_by_path or by_path.get(str(compact_fallback.resolve()))
            stamp = _stamp(st)
            old_cursor = cursors.get(pstr)
            valid = (old_cursor and prev_by_path and old_cursor["version"] == adapter.version
                     and old_cursor["session_id"] == prev_by_path["session_id"]
                     and prev_by_path["parser_version"] == adapter.version)
            failure = conn.execute("SELECT failures FROM read_failures WHERE path=? AND stamp=?",
                                   (pstr, stamp + pair_stamp)).fetchone()
            if not force and failure and failure[0] >= 3:
                warnings.append(f"{kind}: repeated read failure")
                continue
            if (
                not force
                and not failure
                and (not adapter.resumable or (valid and old_cursor["stamp"] == stamp))
                and prev_by_path is not None
                and int(prev_by_path.get("parser_version", 1)) == adapter.version
                and prev_by_path["agy_pair_stamp"] == pair_stamp
                and (pair_stamp or (prev_by_path["mtime_ns"] == st.st_mtime_ns and prev_by_path["size"] == st.st_size))
            ):
                if prev_by_path["skipped_subagent"]:
                    skipped_subagents += 1
                continue

            parser_fn = adapter.parse
            offset = base = 0
            try:
                if adapter.resumable:
                    candidate = old_cursor if (valid and not force and not old_cursor["has_fallback"]
                                               and not prev_by_path["skipped_subagent"]) else None
                    offset, boundary, digest, checked = _read_boundary(fp, candidate, st)
                    checked_bytes += checked
                parsed_bytes += st.st_size - offset
                if offset:
                    _, cwd, turns, parse_errors, is_subagent = parser_fn(fp, gatekeeper, offset=offset)
                    session_id = prev_by_path["session_id"]
                    cwd = prev_by_path["cwd"] or cwd
                    base = prev_by_path["turn_count"]
                    parse_errors += prev_by_path["parse_errors"]
                else:
                    session_id, cwd, turns, parse_errors, is_subagent = parser_fn(fp, gatekeeper)
                if _stamp(fp.stat()) != stamp:
                    warnings.append(f"{kind}: changed during read")
                    continue
            except OSError:
                with conn:
                    conn.execute("""INSERT INTO read_failures VALUES(?,?,1) ON CONFLICT(path) DO UPDATE SET
                        failures=CASE WHEN stamp=excluded.stamp THEN failures+1 ELSE 1 END, stamp=excluded.stamp""",
                        (pstr, stamp + pair_stamp))
                warnings.append(f"{kind}: read failure")
                continue
            if compact_stat is not None:
                try:
                    parsed_bytes += compact_stat.st_size
                    compact_result = parser_fn(compact_fallback, gatekeeper)
                except OSError:
                    warnings.append("agy: compact read failed")
                    continue
                if len(compact_result[2]) > len(turns):
                    pstr = str(compact_fallback.resolve())
                    st = compact_stat
                    session_id, cwd, turns, parse_errors, is_subagent = compact_result
            total_parse_errors += parse_errors - (prev_by_path["parse_errors"] if offset else 0)
            count = base + len(turns)

            fallback_ts = _iso_from_mtime(st.st_mtime_ns)
            first_ts = next((t["ts"] for t in turns if t["ts"]), fallback_ts)
            last_ts = next((t["ts"] for t in reversed(turns) if t["ts"]), fallback_ts)

            if base:
                first_ts = prev_by_path["first_ts"]
                if not turns:
                    last_ts = prev_by_path["last_ts"]

            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if adapter.resumable:
                    live = conn.execute("SELECT * FROM read_cursors WHERE path=?", (pstr,)).fetchone()
                    try:
                        current_stamp = _stamp(fp.stat())
                    except OSError:
                        current_stamp = None
                    if (dict(live) if live else None) != old_cursor or current_stamp != stamp:
                        conn.rollback()
                        warnings.append(f"{kind}: concurrent change")
                        continue
                if conn.execute("SELECT 1 FROM retired_sources WHERE marker=?", (lifecycle.marker(session_id),)).fetchone():
                    conn.rollback()
                    continue
                live_rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM episode_sources WHERE session_id=? OR file_path=?",
                        (session_id, pstr),
                    )
                ]
                if any(r["file_path"].startswith("archive://") for r in live_rows):
                    conn.rollback()
                    continue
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
                    and count < int(live_prev["turn_count"])
                    and Path(live_prev["file_path"]).is_file()
                ):
                    conn.rollback()
                    continue

                for old in live_rows:
                    if old["session_id"] != session_id:
                        lifecycle.quarantine(conn, old, datetime.now(timezone.utc).timestamp())
                if live_prev and live_prev["session_id"] != session_id:
                    live_prev = None
                prev_consolidated = min(int(live_prev["consolidated_turns"]), count) if live_prev else 0
                # Switching AGY from compact to full expands previously summarized turns.
                if (prev_consolidated and not offset and live_prev["parser_version"] == adapter.version
                        and live_prev["file_path"] == pstr):
                    previous = conn.execute("SELECT turn_index, role, content FROM turns WHERE session_id=? AND turn_index<? ORDER BY turn_index",
                                            (session_id, prev_consolidated))
                    for idx, role, content in previous:
                        if (role, content) != (turns[idx]["role"], turns[idx]["content"]):
                            prev_consolidated = idx
                            break
                if is_subagent:
                    skipped_subagents += 1
                    new_status = "subagent_skipped"
                elif not count:
                    new_status = "empty"
                elif live_prev and live_prev["status"] == "excluded_dir":
                    new_status = "excluded_dir"
                elif count > prev_consolidated:
                    new_status = "pending"
                else:
                    new_status = live_prev["status"] if live_prev else "pending"
                last_cons_at = live_prev["last_consolidated_at"] if live_prev else ""
                if not cwd and live_prev and live_prev.get("cwd") and (offset or kind == "agy"):
                    cwd = live_prev["cwd"]

                conn.execute(
                    "DELETE FROM episode_sources WHERE (session_id=? AND file_path!=?) OR (file_path=? AND session_id!=?)",
                    (session_id, pstr, pstr, session_id),
                )
                if not offset:
                    conn.execute("DELETE FROM turns WHERE session_id=?", (session_id,))
                conn.execute("DELETE FROM read_failures WHERE path=?", (pstr,))
                if adapter.resumable:
                    conn.execute("INSERT OR REPLACE INTO read_cursors VALUES(?,?,?,?,?,?,?)",
                                 (pstr, stamp, boundary, digest, session_id, adapter.version,
                                  int(any(not t["ts"] for t in turns))))
                for idx, t in enumerate(turns, base):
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
                        count,
                        parse_errors,
                        int(is_subagent),
                        prev_consolidated,
                        new_status,
                        last_cons_at,
                        adapter.version,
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
                "turn_count": count,
                "parse_errors": parse_errors,
                "skipped_subagent": int(is_subagent),
                "consolidated_turns": prev_consolidated,
                "status": new_status,
                "last_consolidated_at": last_cons_at,
                "parser_version": adapter.version,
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
        "parser_input_bytes": parsed_bytes,
        "prefix_check_bytes": checked_bytes,
        "warnings": warnings,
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


def project_matcher(home, project):
    projects = auth_policy.load_runtime_config(home, include_env=False).sources.projects
    if project not in projects:
        raise ValueError("unknown project")
    roots = sorted(((Path(p).resolve(), key) for key, p in projects.items()),
                   key=lambda pair: len(pair[0].parts), reverse=True)

    def belongs(kind, cwd, session_id):
        if kind in ("web", "hub"):
            return session_id.split(":", 2)[-1] == project
        if kind not in ("codex", "claude") or not cwd or not Path(cwd).is_absolute():
            return False
        try:
            path = Path(cwd).resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return next((key for root, key in roots if path.is_relative_to(root)), None) == project

    return belongs


def search_page(home: Path, query: str, *, cursor: str | None = None, fresh: bool = False,
                limit: int = 5, **filters) -> dict[str, Any]:
    state = ensure_index(home, fresh=fresh)
    with closing(open_episodes_db(home)) as db:
        key = db.execute("SELECT cursor_key FROM index_state WHERE id=1").fetchone()[0]
    project = filters.get("project")
    projects = auth_policy.load_runtime_config(home, include_env=False).sources.projects if project else {}
    binding = json.dumps(["owner", state["generation"], query, filters, projects], sort_keys=True).encode()

    def signed(position):
        return f"{position}." + hmac.digest(key, binding + str(position).encode(), "sha256").hex()

    offset = 0
    if cursor is not None:
        prefix = cursor.partition(".")[0]
        if not (cursor.isascii() and prefix.isdecimal() and len(prefix) < 16
                and hmac.compare_digest(cursor, signed(int(prefix)))):
            raise ValueError("invalid or stale cursor; restart search")
        offset = int(prefix)
    limit = max(1, min(limit, 10))
    matches = search_sessions(home, query, limit=limit, _page_offset=offset, **filters)
    if index_status(home)["generation"] != state["generation"]:
        raise ValueError("index changed; restart search")
    token = signed(offset + limit) if len(matches) > limit else None
    return {**state, "matches": matches[:limit], "next_cursor": token}


def search_sessions(
    home: Path,
    query: str,
    *,
    source: str | None = None,
    limit: int = 5,
    project: str | None = None,
    sources: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    role: str | None = None,
    exclude_session_id: str | None = None,
    group_by: str = "turn",
    sort: str = "relevance",
    _page_offset: int | None = None,
    auto_sync: bool = False,
) -> list[dict[str, Any]]:
    """Search across harvested Antigravity, Claude Code, and Codex conversations."""
    if source is not None and sources is not None:
        raise ValueError("source and sources are mutually exclusive")
    if group_by not in ("turn", "session") or sort not in ("relevance", "newest"):
        raise ValueError("invalid group_by or sort")
    if role is not None and role not in ("user", "assistant"):
        raise ValueError("invalid role")
    clean_q = query.strip()[: store.QUERY_MAX]
    if not clean_q:
        return []
    limit = max(1, min(int(limit), 10))
    if auto_sync:
        ensure_index(home)

    terms = list({t.lower(): t for t in store.TOKEN.findall(clean_q)}.values())[:8]
    long_terms = [t for t in terms if len(t) >= 3]
    short_terms = [t for t in terms if len(t) < 3]

    conditions: list[str] = []
    params: dict[str, Any] = {"query": clean_q, "limit": limit + int(_page_offset is not None),
                              "offset": _page_offset or 0}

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

    filters = []
    if sources is not None or source:
        kinds = sources if sources is not None else [source]
        names = []
        for i, kind in enumerate(kinds):
            names.append(f":kind{i}")
            params[f"kind{i}"] = kind.strip().lower()
        filters.append("t.kind IN (" + ",".join(names) + ")")
    if role:
        filters.append("t.role = :role")
        params["role"] = role
    if exclude_session_id:
        filters.append("t.session_id != :excluded")
        params["excluded"] = exclude_session_id
    for name, value, op in (("since", since, ">="), ("until", until, "<")):
        if value is not None:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            filters.append(f"julianday(t.ts) {op} julianday(:{name})")
            params[name] = dt.astimezone(timezone.utc).isoformat()
    if project is not None:
        belongs = project_matcher(home, project)
        filters.append("belongs(t.kind, s.cwd, t.session_id)")
    suffix = "".join(" AND " + clause for clause in filters)
    conn = open_episodes_db(home)
    try:
        if project is not None:
            conn.create_function("belongs", 3, belongs)

        def ranked(predicates, weight):
            stable = "julianday(ts) DESC, session_id, turn_index"
            best = "points DESC, exact DESC, " + stable
            order = stable if sort == "newest" else best
            if sort == "newest" and group_by == "session":
                order = "latest DESC, session_id"
            grouped = "WHERE pos=1" if group_by == "session" else ""
            return conn.execute(f"""
                WITH hits AS (
                    SELECT t.rowid AS rid, t.session_id, t.turn_index, t.ts,
                           ({weight}) AS points, instr(lower(t.content),lower(:query))>0 AS exact
                    FROM turns t JOIN episode_sources s ON s.session_id=t.session_id
                    WHERE ({" OR ".join(predicates)}) {suffix}
                ), ranked AS (
                    SELECT *, row_number() OVER (PARTITION BY session_id ORDER BY {best}) AS pos,
                           max(julianday(ts)) OVER (PARTITION BY session_id) AS latest,
                           count(*) OVER (PARTITION BY session_id) AS hits_count FROM hits
                ), page AS (
                    SELECT *, row_number() OVER (ORDER BY {order}) AS seq FROM ranked {grouped}
                    ORDER BY seq LIMIT :limit OFFSET :offset
                )
                SELECT t.*, s.cwd, page.hits_count FROM page JOIN turns t ON t.rowid=page.rid
                LEFT JOIN episode_sources s ON s.session_id=t.session_id ORDER BY page.seq
            """, params).fetchall()

        rows = ranked(conditions, score)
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
                bg_conds: list[str] = []
                for i, bg in enumerate(bigrams):
                    k = f"bg{i}"
                    params[k] = bg
                    bg_conds.append(f"(instr(lower(t.content), lower(:{k})) > 0)")
                rows = ranked(bg_conds, " + ".join(bg_conds))
                terms = bigrams
    finally:
        conn.close()

    return [
        {
            "session_id": r["session_id"],
            "source": r["kind"],
            **({"hit_count": r["hits_count"]} if group_by == "session" else {}),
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
        ensure_index(home)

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
    project: str | None = None,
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
        ensure_index(home)

    conn = open_episodes_db(home)
    try:
        conn.execute("BEGIN")
        src = conn.execute(
            "SELECT session_id, kind, cwd, first_ts, last_ts, turn_count FROM episode_sources WHERE session_id=?",
            (sid,),
        ).fetchone()
        if src is None or (project and not project_matcher(home, project)(src["kind"], src["cwd"], sid)):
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
