"""Read-only incremental heading-chunked FTS5 index over local Obsidian Markdown folders."""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import auth_policy, store

SKIP_DIR_NAMES = {".obsidian", ".trash", ".git", "node_modules", ".venv", "__pycache__"}
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_CHUNK_CHARS = 6000
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_FRONTMATTER_PRIVATE_RE = re.compile(
    r"^(?:private\s*:\s*(?:true|yes|1)|agent_access\s*:\s*(?:hidden|none|private))\s*$",
    re.IGNORECASE,
)

OBSIDIAN_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    title TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    title TEXT NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    mtime_ns INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    title, heading, body, tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS chunks_add AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, title, heading, body)
    VALUES(new.id, new.title, new.heading, new.body);
END;
CREATE TRIGGER IF NOT EXISTS chunks_delete AFTER DELETE ON chunks BEGIN
    DELETE FROM chunks_fts WHERE rowid=old.id;
END;
"""


def _open_index(home: Path) -> sqlite3.Connection:
    home = auth_policy.ensure_outside_repo(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_path = home / "obsidian_index.sqlite3"
    conn = sqlite3.connect(str(db_path), timeout=store.BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    with conn:
        mode = "wal" if store.supports_safe_wal(sqlite3.sqlite_version_info) else "delete"
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.executescript(OBSIDIAN_SCHEMA)
    return conn


def _parse_frontmatter(text: str) -> tuple[bool, str]:
    """Return (is_private, body_without_frontmatter) for optional leading YAML frontmatter."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False, text
    end_idx = None
    for i in range(1, min(len(lines), 80)):
        if lines[i].strip() in ("---", "..."):
            end_idx = i
            break
    if end_idx is None:
        return False, text
    fm_lines = lines[1:end_idx]
    is_private = any(_FRONTMATTER_PRIVATE_RE.match(line.strip()) for line in fm_lines)
    rest = "\n".join(lines[end_idx + 1 :]).strip()
    return is_private, rest


def _split_long_section(heading: str, text: str) -> list[tuple[str, str]]:
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= MAX_CHUNK_CHARS:
        return [(heading, cleaned)]
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    buf_len = 0
    for para in cleaned.split("\n\n"):
        p = para.strip()
        if not p:
            continue
        if buf and buf_len + len(p) + 2 > MAX_CHUNK_CHARS:
            parts.append((heading, "\n\n".join(buf)))
            buf = []
            buf_len = 0
        if len(p) > MAX_CHUNK_CHARS:
            for start in range(0, len(p), MAX_CHUNK_CHARS):
                parts.append((heading, p[start : start + MAX_CHUNK_CHARS]))
        else:
            buf.append(p)
            buf_len += len(p) + 2
    if buf:
        parts.append((heading, "\n\n".join(buf)))
    return parts


def split_markdown_chunks(text: str) -> list[tuple[str, str]]:
    """Split Markdown into (heading, body) chunks on #/##/### headings outside code fences."""
    sections: list[tuple[str, list[str]]] = [("", [])]
    in_fence = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            sections[-1][1].append(line)
            continue
        if not in_fence:
            m = _HEADING_RE.match(line)
            if m:
                heading = m.group(2).strip()[: store.TITLE_MAX]
                sections.append((heading, [line]))
                continue
        sections[-1][1].append(line)

    chunks: list[tuple[str, str]] = []
    for heading, lines in sections:
        chunks.extend(_split_long_section(heading, "\n".join(lines)))
    if not chunks and text.strip():
        chunks.append(("", text.strip()[:MAX_CHUNK_CHARS]))
    return chunks


def _iter_markdown_files(roots: list[str]) -> list[tuple[str, str, Path]]:
    found: list[tuple[str, str, Path]] = []
    for raw_root in roots:
        root = Path(raw_root).expanduser()
        if not root.is_dir():
            continue
        root_resolved = root.resolve()
        root_str = str(root_resolved)
        for dirpath, dirnames, filenames in os.walk(root_resolved):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES and not d.startswith(".")]
            for name in filenames:
                if not name.lower().endswith(".md"):
                    continue
                fp = Path(dirpath) / name
                rel = fp.relative_to(root_resolved).as_posix()
                found.append((root_str, rel, fp))
    return found


def sync_obsidian_index(home: Path, roots: list[str]) -> dict[str, int]:
    """Incrementally index .md files from configured Obsidian directories without modifying source files."""
    conn = _open_index(home)
    updated = 0
    removed = 0
    skipped_private = 0
    try:
        with conn:
            existing = {
                r["path"]: (r["mtime_ns"], r["size"])
                for r in conn.execute("SELECT path, mtime_ns, size FROM files")
            }
            chunked_paths = {
                r["path"] for r in conn.execute("SELECT DISTINCT path FROM chunks")
            }
            seen: set[str] = set()
            for root_str, rel, fp in _iter_markdown_files(roots):
                pstr = str(fp)
                try:
                    st = fp.stat()
                except OSError:
                    continue
                prev = existing.get(pstr)
                if prev == (st.st_mtime_ns, st.st_size) and pstr in chunked_paths:
                    seen.add(pstr)
                    continue
                try:
                    with fp.open("rb") as f:
                        raw = f.read(MAX_FILE_BYTES)
                    decoded = raw.decode("utf-8-sig", errors="replace").replace("\x00", "").strip()
                except OSError:
                    continue
                is_private, body = _parse_frontmatter(decoded)
                if is_private:
                    skipped_private += 1
                    continue
                seen.add(pstr)
                title = fp.stem[: store.TITLE_MAX]
                chunks = split_markdown_chunks(body)
                conn.execute(
                    """
                    INSERT INTO files(path, root, rel_path, title, mtime_ns, size, body)
                    VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(path) DO UPDATE SET
                        root=excluded.root,
                        rel_path=excluded.rel_path,
                        title=excluded.title,
                        mtime_ns=excluded.mtime_ns,
                        size=excluded.size,
                        body=excluded.body
                    """,
                    (pstr, root_str, rel, title, st.st_mtime_ns, st.st_size, ""),
                )
                conn.execute("DELETE FROM chunks WHERE path=?", (pstr,))
                for heading, chunk_body in chunks:
                    conn.execute(
                        """
                        INSERT INTO chunks(path, root, rel_path, title, heading, mtime_ns, body)
                        VALUES(?,?,?,?,?,?,?)
                        """,
                        (pstr, root_str, rel, title, heading, st.st_mtime_ns, chunk_body),
                    )
                updated += 1

            stale = [p for p in existing if p not in seen]
            for p in stale:
                conn.execute("DELETE FROM chunks WHERE path=?", (p,))
                conn.execute("DELETE FROM files WHERE path=?", (p,))
                removed += 1
            total = conn.execute("SELECT count(*) FROM files").fetchone()[0]
            total_chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    finally:
        conn.close()
    return {
        "indexed": int(total),
        "chunks": int(total_chunks),
        "updated": updated,
        "removed": removed,
        "skipped_private": skipped_private,
    }


def search_obsidian(
    home: Path,
    roots: list[str],
    query: str,
    *,
    limit: int = 3,
    auto_sync: bool = True,
) -> list[dict[str, Any]]:
    """Search heading-chunked Obsidian Markdown notes with FTS5 trigram + short CJK fallback."""
    from .lifecycle import check_generated_reads
    check_generated_reads(home)
    if not roots:
        return []
    clean_q = query.strip()[: store.QUERY_MAX]
    if not clean_q:
        return []
    limit = max(1, min(int(limit), 8))
    if auto_sync:
        sync_obsidian_index(home, roots)

    terms = list({t.lower(): t for t in store.TOKEN.findall(clean_q)}.values())[:8]
    long_terms = [t for t in terms if len(t) >= 3]
    short_terms = [t for t in terms if len(t) < 3]

    fetch_limit = min(limit * 4, 32)
    conditions: list[str] = []
    params: dict[str, Any] = {"query": clean_q, "limit": fetch_limit}

    def contains(column: str, key: str) -> str:
        return f"instr(lower(c.{column}), lower(:{key})) > 0"

    def row_matches(key: str) -> str:
        return f"({contains('title', key)} OR {contains('heading', key)} OR {contains('body', key)})"

    if long_terms:
        conditions.append("c.id IN (SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH :fts)")
        params["fts"] = " OR ".join(f'"{t}"' for t in long_terms)
    keys: list[str] = []
    for i, term in enumerate(terms):
        key = f"term{i}"
        keys.append(key)
        params[key] = term
        if term in short_terms:
            conditions.append(row_matches(key))
    conditions.append(row_matches("query"))
    score = " + ".join(row_matches(k) for k in keys) or row_matches("query")

    sql = f"""
        SELECT c.path, c.rel_path, c.title, c.heading, c.body
        FROM chunks c
        WHERE {" OR ".join(conditions)}
        ORDER BY ({score}) DESC, ({contains('title', 'query')}) DESC,
                 ({contains('heading', 'query')}) DESC,
                 ({contains('body', 'query')}) DESC, c.mtime_ns DESC
        LIMIT :limit
    """
    conn = _open_index(home)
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
                bg_params: dict[str, Any] = {"limit": fetch_limit}
                bg_conds: list[str] = []
                for i, bg in enumerate(bigrams):
                    key = f"bg{i}"
                    bg_params[key] = bg
                    bg_conds.append(row_matches(key))
                bg_score = " + ".join(bg_conds)
                bg_sql = f"""
                    SELECT c.path, c.rel_path, c.title, c.heading, c.body
                    FROM chunks c
                    WHERE {" OR ".join(bg_conds)}
                    ORDER BY ({bg_score}) DESC, c.mtime_ns DESC
                    LIMIT :limit
                """
                rows = conn.execute(bg_sql, bg_params).fetchall()
                terms = bigrams
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for r in rows:
        if r["path"] in seen_paths:
            continue
        seen_paths.add(r["path"])
        results.append(
            {
                "path": r["path"],
                "rel_path": r["rel_path"],
                "title": r["title"],
                "heading": r["heading"],
                "excerpt": store._excerpt(r["body"], clean_q, terms),
                "truncated": len(r["body"]) > store.EXCERPT_MAX,
            }
        )
        if len(results) >= limit:
            break
    return results
