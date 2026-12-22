"""Owner-only recovery and retirement of indexed file sources."""
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import auth_policy, memory_consolidator

WINDOW = 30 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_cleanup(session TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS retired_sources(
    marker TEXT PRIMARY KEY, confirmed REAL NOT NULL, source TEXT, cleaned INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS retired_turns (
    id TEXT PRIMARY KEY, session_id TEXT, kind TEXT, turn_index INTEGER, role TEXT,
    content TEXT, ts TEXT, raw_chars INTEGER
);
CREATE INDEX IF NOT EXISTS retired_by_session ON retired_turns(session_id);
CREATE TABLE IF NOT EXISTS memory_evidence(
    item TEXT NOT NULL, session TEXT NOT NULL, turn INTEGER NOT NULL, kind TEXT NOT NULL,
    PRIMARY KEY(item,session,turn,kind)
);
CREATE TABLE IF NOT EXISTS topic_evidence(
    topic TEXT, session TEXT, PRIMARY KEY(topic,session)
);
CREATE TABLE IF NOT EXISTS summary_evidence(
    session TEXT, month TEXT, digest TEXT, PRIMARY KEY(session,month,digest)
);
"""


def marker(sid):
    return hashlib.sha256(sid.encode()).hexdigest()


def check_generated_reads(home):
    if not (home / "episodes.sqlite3").exists():
        return
    from . import episodes
    with closing(episodes.open_episodes_db(home)) as db:
        if db.execute("SELECT 1 FROM pending_cleanup LIMIT 1").fetchone():
            raise RuntimeError("generated files pending cleanup; run memory sync")


def _is_missing(path):
    try:
        path.stat()
    except FileNotFoundError:
        return True
    return False


def _remove_summaries(home, db, sid):
    cfg = auth_policy.load_runtime_config(home)
    directory = auth_policy.resolve_memory_output_dir(cfg)
    if not directory:
        return
    affected = {r[0] for r in db.execute("""SELECT id FROM memory_items WHERE origin!='manual'
                AND (source_session_id=? OR id IN (SELECT item FROM memory_evidence WHERE session=?))""",
                (sid, sid))}
    for name in ("USER.manual-backup.md", "FACTS.manual-backup.md"):
        backup = directory / name
        if backup.is_file() and not backup.is_symlink():
            original = backup.read_text(encoding="utf-8")
            kept = []
            for line in original.splitlines(keepends=True):
                match = memory_consolidator._BULLET_ID_RE.match(line.strip())
                if not match or match.group(1) not in affected:
                    kept.append(line)
            if "".join(kept) != original:
                backup.write_text("".join(kept), encoding="utf-8")
    for month, digest in db.execute("SELECT month,digest FROM summary_evidence WHERE session=?", (sid,)):
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            continue
        path = directory / "sessions" / (month + ".md")
        if path.is_file() and not path.is_symlink():
            original = path.read_text(encoding="utf-8")
            parts = re.split(r"(?m)(?=^## )", original)
            kept = "".join(part for part in parts if memory_consolidator._sha256(part) != digest)
            if kept != original:
                tmp = path.with_suffix(".md.retiring")
                if tmp.exists():
                    if tmp.is_symlink() or tmp.read_text(encoding="utf-8") != kept:
                        raise RuntimeError("summary repair needs local review")
                else:
                    with tmp.open("x", encoding="utf-8") as stream:
                        stream.write(kept)
                if path.read_text(encoding="utf-8") != original:
                    raise RuntimeError("summary edited during cleanup")
                tmp.replace(path)


def quarantine(db, row, now):
    sid = row["session_id"]
    db.execute("INSERT INTO retired_sources VALUES(?,?,?,0)", (marker(sid), now, json.dumps(row)))
    db.execute("INSERT INTO retired_turns SELECT * FROM turns WHERE session_id=?", (sid,))
    db.execute("DELETE FROM turns WHERE session_id=?", (sid,))
    db.execute("DELETE FROM episode_sources WHERE session_id=?", (sid,))
    db.execute("DELETE FROM read_cursors WHERE session_id=?", (sid,))
    db.execute("""UPDATE memory_items SET status='suspended' WHERE origin!='manual'
                  AND status IN ('active','pending') AND (source_session_id=? OR id IN
                  (SELECT item FROM memory_evidence WHERE session=?))""", (sid, sid))
    db.execute("""DELETE FROM memory_topics WHERE last_session_id=? OR norm_topic IN
                  (SELECT topic FROM topic_evidence WHERE session=?)""", (sid, sid))
    db.execute("DELETE FROM topic_evidence WHERE session=?", (sid,))
    db.execute("INSERT OR IGNORE INTO pending_cleanup VALUES(?)", (sid,))


def reconcile(home, roots, warnings, confirmed_missing=None):
    now = time.time()
    unverified = []
    with closing(memory_consolidator._open_mem_db(home)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for kind, root in roots.items():
            if kind not in ("agy", "codex", "claude"):
                continue
            if any(w.startswith(kind + ":") for w in warnings):
                continue
            try:
                root = root.resolve(strict=True)
                if not root.is_dir():
                    warnings.append(kind + ": unverifiable")
                    continue
                rows = [dict(r) for r in db.execute("SELECT * FROM episode_sources WHERE kind=?", (kind,))
                        if not r["file_path"].startswith("archive://") and root in Path(r["file_path"]).parents]
                if not rows:
                    continue
                missing = []
                for row in rows:
                    path = Path(row["file_path"])
                    if not _is_missing(path):
                        continue
                    if kind == "agy" and any((path.parent / name).exists() for name in
                                             ("transcript.jsonl", "transcript_full.jsonl")):
                        continue
                    target = path
                    while target.parent != root and _is_missing(target.parent):
                        target = target.parent
                    if target.name not in {p.name for p in target.parent.iterdir()} and _is_missing(path):
                        missing.append(row)
                    else:
                        warnings.append(kind + ": unverifiable parent")
            except OSError:
                warnings.append(kind + ": unverifiable")
                continue
            if any(w.startswith(kind + ":") for w in warnings):
                continue
            if len(missing) > 1 or len(missing) == len(rows):
                unverified.extend(row["session_id"] for row in missing if row["session_id"] != confirmed_missing)
                missing = [row for row in missing if row["session_id"] == confirmed_missing]
                if any(sid.startswith(kind + ":") for sid in unverified):
                    warnings.append(kind + ": verify missing sources")
            for row in missing:
                sid = row["session_id"]
                cursor = db.execute("SELECT * FROM read_cursors WHERE path=?", (row["file_path"],)).fetchone()
                if cursor:
                    identity = ":".join(cursor["stamp"].split(":")[:2])
                    if db.execute("SELECT 1 FROM read_cursors WHERE path!=? AND stamp LIKE ?",
                                  (row["file_path"], identity + ":%")).fetchone():
                        warnings.append(kind + ": possible rename")
                        continue
                    row["recovery_cursor"] = dict(cursor)
                quarantine(db, row, now)
        changes = [r[0] for r in db.execute("SELECT session FROM pending_cleanup")]
        expired = [r[0] for r in db.execute("SELECT marker FROM retired_sources WHERE source IS NOT NULL AND confirmed<=?",
                                            (now - WINDOW,))]
    if changes:
        memory_consolidator.absorb_obsidian_edits(home)
        with closing(memory_consolidator._open_mem_db(home)) as db:
            for sid in changes:
                _remove_summaries(home, db, sid)
        memory_consolidator.render_all_markdown(home)
        cfg = auth_policy.load_runtime_config(home)
        if cfg.sources.obsidian_dirs:
            from . import obsidian_index
            obsidian_index.sync_obsidian_index(home, cfg.sources.obsidian_dirs)
        with closing(memory_consolidator._open_mem_db(home)) as db, db:
            db.executemany("DELETE FROM pending_cleanup WHERE session=?", [(sid,) for sid in changes])
    for key in expired:
        manage(home, "purge", key, confirm=True)
    return unverified


def manage(home, operation, key=None, *, confirm=False):
    now = time.time()
    with closing(memory_consolidator._open_mem_db(home)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if operation == "list":
            return [{"marker": r["marker"], "session_id": json.loads(r["source"])["session_id"] if r["source"] else None,
                     "recoverable": bool(r["source"] and now < r["confirmed"] + WINDOW),
                     "expires_at": r["confirmed"] + WINDOW, "purged": bool(r["cleaned"]),
                     "state": "purged" if r["cleaned"] else "quarantined"}
                    for r in db.execute("SELECT * FROM retired_sources")]
        row = db.execute("SELECT * FROM retired_sources WHERE marker=?", (key,)).fetchone()
        if not row:
            raise ValueError("unknown quarantine marker")
        if operation == "allow-import" and row["cleaned"] and confirm:
            db.execute("DELETE FROM retired_sources WHERE marker=?", (key,))
            return {"allowed": True}
        if not row["source"]:
            raise ValueError("already purged")
        src = json.loads(row["source"])
        sid = src["session_id"]
        affected = [r[0] for r in db.execute("""SELECT id FROM memory_items WHERE source_session_id=?
                         UNION SELECT item FROM memory_evidence WHERE session=?
                         UNION SELECT item FROM revisions WHERE source=?""", (sid, sid, sid))]
        if not confirm:
            return {"operation": operation, "session_id": sid, "affected": affected, "confirmation_required": True}
        if operation == "restore":
            if now >= row["confirmed"] + WINDOW:
                raise ValueError("recovery window expired")
            path = Path(src["file_path"])
            if _is_missing(path):
                src["file_path"] = "archive://" + key
                src["status"] = "archived"
            else:
                from . import episodes
                cursor = src.get("recovery_cursor")
                if cursor and cursor["offset"]:
                    offset, _, _, _ = episodes._read_boundary(path, cursor, path.stat())
                    if offset != cursor["offset"]:
                        raise ValueError("source identity changed")
                elif src["kind"] == "agy":
                    from .privacy import PrivacyGatekeeper
                    identity, _, turns, errors, _ = episodes.parse_agy_transcript(
                        path, PrivacyGatekeeper(redact_home_path=False))
                    saved = db.execute("SELECT role,content FROM retired_turns WHERE session_id=? ORDER BY turn_index",
                                       (sid,)).fetchall()
                    if (identity != sid or errors or not saved or
                            [tuple(r) for r in saved] != [(t["role"], t["content"]) for t in turns[:len(saved)]]):
                        raise ValueError("source identity changed")
                else:
                    raise ValueError("source identity unavailable")
                src["parser_version"] = 0
            cols = [r[1] for r in db.execute("PRAGMA table_info(episode_sources)")]
            db.execute("INSERT INTO episode_sources VALUES(" + ",".join("?" for _ in cols) + ")",
                       [src[k] for k in cols])
            db.execute("INSERT INTO turns SELECT * FROM retired_turns WHERE session_id=?", (sid,))
            db.execute("DELETE FROM retired_sources WHERE marker=?", (key,))
        elif operation == "purge":
            if db.execute("SELECT 1 FROM pending_cleanup WHERE session=?", (sid,)).fetchone():
                raise ValueError("cleanup pending; run memory sync")
            db.execute("""DELETE FROM memory_items WHERE origin!='manual' AND
                          (source_session_id=? OR id IN (SELECT item FROM memory_evidence WHERE session=?))""",
                       (sid, sid))
            db.executemany("DELETE FROM revisions WHERE item=?", [(i,) for i in affected])
            db.execute("DELETE FROM summary_evidence WHERE session=?", (sid,))
            db.execute("DELETE FROM memory_evidence WHERE session=?", (sid,))
            db.execute("DELETE FROM memory_topics WHERE last_session_id=?", (sid,))
            db.execute("UPDATE retired_sources SET source=NULL, cleaned=1 WHERE marker=?", (key,))
        else:
            raise ValueError("invalid operation")
        db.execute("DELETE FROM retired_turns WHERE session_id=?", (sid,))
        return {"operation": operation, "marker": key}


def check_restore(home, candidate):
    """Offline preflight. Reject stale credentials and missing quarantine or purge markers."""
    current = auth_policy.ensure_outside_repo(home)
    restored = auth_policy.ensure_outside_repo(candidate)
    if current == restored:
        raise ValueError("select a separate offline restore directory")
    issues = []
    for filename, tables in (
        ("auth.sqlite3", ("client_tokens", "connections", "connection_vaults", "egress_policies")),
        ("episodes.sqlite3", ("retired_sources", "pending_cleanup")),
    ):
        with closing(sqlite3.connect((current / filename).as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("ATTACH DATABASE ? AS restored", ((restored / filename).as_uri() + "?mode=ro",))
            for table in tables:
                try:
                    mismatch = any(db.execute(f"SELECT * FROM {a}.{table} EXCEPT SELECT * FROM {b}.{table} LIMIT 1")
                                   .fetchone() for a, b in (("main", "restored"), ("restored", "main")))
                except sqlite3.OperationalError:
                    mismatch = True
                if mismatch:
                    issues.append(table)
            if filename == "episodes.sqlite3" and not issues:
                if db.execute("SELECT 1 FROM pending_cleanup LIMIT 1").fetchone():
                    issues.append("pending_cleanup")
                db.create_function("marker", 1, marker)
                if db.execute("""SELECT 1 FROM restored.episode_sources s JOIN main.retired_sources r
                                 ON r.marker=marker(s.session_id) LIMIT 1""").fetchone():
                    issues.append("retired session visible")
    if issues:
        raise ValueError("restore blocked; verify latest state of " + ", ".join(issues))
    return {"authorization_and_quarantine": "matched", "offline_only": True}
