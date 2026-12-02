import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}", re.ASCII)
IDENT = re.compile(r"[a-f0-9]{32}", re.ASCII)
TOKEN = re.compile(r"[\u3400-\u9fff]+|[^\W_]+", re.UNICODE)
BUSY_TIMEOUT_SECONDS = 5.0
TITLE_MAX = 96
QUERY_MAX = 180
PROPOSAL_MAX = 1500
EXCERPT_MAX = 320
RESULT_MAX = 5
GENERAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id TEXT PRIMARY KEY, project TEXT NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""
SHARED_SCHEMA = GENERAL_SCHEMA + """
CREATE INDEX IF NOT EXISTS notes_scope ON notes(project, created_at);
CREATE VIRTUAL TABLE IF NOT EXISTS text_index USING fts5(
    title, body, tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS notes_add AFTER INSERT ON notes BEGIN
    INSERT INTO text_index(rowid, title, body) VALUES(new.rowid, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS notes_delete AFTER DELETE ON notes BEGIN
    DELETE FROM text_index WHERE rowid=old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS notes_update AFTER UPDATE OF title, body ON notes
WHEN old.title IS NOT new.title OR old.body IS NOT new.body BEGIN
    DELETE FROM text_index WHERE rowid=old.rowid;
    INSERT INTO text_index(rowid, title, body) VALUES(new.rowid, new.title, new.body);
END;
"""
QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, client TEXT NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL
);
"""
DISPATCH_SCHEMA = """
PRAGMA secure_delete=ON;
CREATE TABLE IF NOT EXISTS dispatches (
    id TEXT PRIMARY KEY, agent TEXT NOT NULL, expires_at INTEGER NOT NULL,
    fingerprint TEXT NOT NULL, state TEXT NOT NULL, packet TEXT,
    updated_at INTEGER NOT NULL
);
"""
LAYOUT = {"private": GENERAL_SCHEMA, "shared": SHARED_SCHEMA,
          "inbox": QUEUE_SCHEMA, "dispatch": DISPATCH_SCHEMA}
FIELDS = "id, project, title, body, source, created_at"


def root_dir():
    if (value := os.environ.get("PAH_HOME")):
        return Path(value).expanduser().resolve()
    if sys.platform == "win32" and (value := os.environ.get("LOCALAPPDATA")):
        return Path(value) / "PersonalAIHub"
    return Path.home() / ".local" / "share" / "personal-ai-hub"


def slug(value):
    if not SLUG.fullmatch(value):
        raise ValueError("project/client must use 1–48 lowercase ASCII letters, digits, hyphens or underscores")
    return value


def note_id(value):
    if not IDENT.fullmatch(value):
        raise ValueError("invalid record ID")
    return value


def bounded(value, label, maximum, *, optional=False):
    value = value.strip()
    if (not value and not optional) or len(value) > maximum or "\x00" in value:
        raise ValueError(f"{label} must contain at most {maximum} characters and no NUL"
                         + ("" if optional else "; it cannot be empty"))
    return value


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def supports_safe_wal(version):
    # Upstream WAL-reset fix and its official backports; unknown vendor builds
    # deliberately keep the rollback journal.
    return (version >= (3, 51, 3) or (3, 50, 7) <= version < (3, 51, 0)
            or (3, 44, 6) <= version < (3, 45, 0))


@contextmanager
def connect(home, kind, *, readonly=False, migrating=False):
    path = home / f"{kind}.sqlite3"
    # Fail if a database is missing instead of quietly creating an empty one.
    mode = "ro" if readonly else "rw"
    connection = sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}",
                                 uri=True, timeout=BUSY_TIMEOUT_SECONDS)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            if kind == "dispatch" and not readonly:
                connection.execute("PRAGMA secure_delete=ON")
            if (not readonly and not migrating and not supports_safe_wal(sqlite3.sqlite_version_info)
                    and connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"):
                raise RuntimeError("this SQLite build is not WAL-safe; stop other hub sessions and run init")
            yield connection
    finally:
        connection.close()


def initialize(home):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal_mode = "wal" if supports_safe_wal(sqlite3.sqlite_version_info) else "delete"
    for kind, schema in LAYOUT.items():
        path = home / f"{kind}.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with connect(home, kind, migrating=True) as db:
            if kind == "shared" and sqlite3.sqlite_version_info < (3, 34, 0):
                raise RuntimeError("SQLite 3.34+ with FTS5 trigram support is required")
            # Avoid deliberately retaining task payloads in a persistent WAL file.
            mode = "delete" if kind == "dispatch" else journal_mode
            if db.execute(f"PRAGMA journal_mode={mode}").fetchone()[0] != mode:
                raise RuntimeError(f"could not set the {kind} journal mode; close other sessions and use a local directory")
            db.executescript(schema)


def add_private(home, project, title, body, source=""):
    row = (uuid4().hex, slug(project), bounded(title, "title", TITLE_MAX),
           bounded(body, "body", 4000), bounded(source, "source", 120, optional=True), timestamp())
    with connect(home, "private") as db:
        db.execute("INSERT INTO notes VALUES(?,?,?,?,?,?)", row)
    return row[0]


def list_notes(home, kind, project=None):
    if kind not in {"private", "shared"}:
        raise ValueError("invalid note store")
    with connect(home, kind, readonly=True) as db:
        if project is not None:
            return [dict(r) for r in db.execute(
                f"SELECT {FIELDS} FROM notes WHERE project=? ORDER BY created_at,id", (slug(project),))]
        return [dict(r) for r in db.execute(f"SELECT {FIELDS} FROM notes ORDER BY created_at,id")]


def get_note(home, kind, record):
    if kind not in {"private", "shared"}:
        raise ValueError("invalid note store")
    with connect(home, kind, readonly=True) as db:
        row = db.execute(f"SELECT {FIELDS} FROM notes WHERE id=?", (note_id(record),)).fetchone()
    if row is None:
        raise ValueError("record not found")
    return dict(row)


def update_private(home, record, *, title=None, body=None, source=None):
    values = {}
    if title is not None:
        values["title"] = bounded(title, "title", TITLE_MAX)
    if body is not None:
        values["body"] = bounded(body, "body", 4000)
    if source is not None:
        values["source"] = bounded(source, "source", 120, optional=True)
    if not values:
        raise ValueError("provide at least one field to update")
    # Column names come only from constants above; all input is bound.
    fields = ", ".join(f"{field}=?" for field in values)
    with connect(home, "private") as db:
        if db.execute(f"UPDATE notes SET {fields} WHERE id=?",
                      (*values.values(), note_id(record))).rowcount != 1:
            raise ValueError("record not found")
    return record


def _share_fields(db, row, source_alias):
    current = db.execute(f"SELECT {FIELDS} FROM notes WHERE id=?", (row["id"],)).fetchone()
    # Omitted aliases preserve the current public label, never the private source.
    if source_alias is None:
        row["source"] = current["source"] if current else ""
    else:
        row["source"] = bounded(source_alias, "source alias", 120, optional=True)
    return current


def preview_publish(home, record, *, source_alias=None):
    row = get_note(home, "private", record)
    with connect(home, "shared", readonly=True) as db:
        _share_fields(db, row, source_alias)
    return row


def publish(home, record, *, source_alias=None):
    row = get_note(home, "private", record)
    with connect(home, "shared") as db:
        db.execute("BEGIN IMMEDIATE")
        current = _share_fields(db, row, source_alias)
        if current is None:
            db.execute("""INSERT INTO notes VALUES(:id,:project,:title,:body,:source,:created_at)""", row)
            return "shared"
        if all(row[k] == current[k] for k in ("title", "body", "source")):
            return "already_shared"
        if (any(row[k] != current[k] for k in ("title", "body"))
                and not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='notes_update'").fetchone()):
            raise RuntimeError("shared index requires an upgrade; stop other hub sessions and run init")
        db.execute("UPDATE notes SET title=?, body=?, source=? WHERE id=?",
                   (row["title"], row["body"], row["source"], row["id"]))
    return "updated"


def delete_note(home, kind, record):
    if kind not in {"private", "shared"}:
        raise ValueError("invalid note store")
    with connect(home, kind) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT project FROM notes WHERE id=?", (note_id(record),)).fetchone()
        if row is None:
            raise ValueError("record not found")
        db.execute("DELETE FROM notes WHERE id=?", (record,))
        if kind == "shared":
            (home / "vault" / "shared" / row["project"] / f"{record}.md").unlink(missing_ok=True)


def _excerpt(body, query, terms):
    if len(body) <= EXCERPT_MAX:
        return body
    match = re.search(re.escape(query), body, re.IGNORECASE)
    if match is None and terms:
        pattern = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
        match = re.search(pattern, body, re.IGNORECASE)
    if match is None:
        return body[:EXCERPT_MAX]
    center = (match.start() + match.end()) // 2
    start = max(0, min(center - EXCERPT_MAX // 2, len(body) - EXCERPT_MAX))
    return body[start:start + EXCERPT_MAX]


def search_shared(home, allowed_project, query, limit=3):
    project = slug(allowed_project)
    query = bounded(query, "query", QUERY_MAX)
    if type(limit) is not int or not 1 <= limit <= RESULT_MAX:
        raise ValueError(f"limit must be between 1 and {RESULT_MAX}")
    terms = list({t.lower(): t for t in TOKEN.findall(query)}.values())[:8]
    # Index longer literals. The remaining (e.g. two-character Chinese) terms
    # use a parameterized substring search restricted to the shared project.
    long_terms = [t for t in terms if len(t) >= 3]
    short_terms = [t for t in terms if len(t) < 3]
    conditions = []
    params = {"project": project, "query": query, "limit": limit}

    def contains(column, key):
        return f"instr(lower(n.{column}), lower(:{key})) > 0"

    def row_matches(key):
        return f"({contains('title', key)} OR {contains('body', key)})"

    if long_terms:
        conditions.append("n.rowid IN (SELECT rowid FROM text_index WHERE text_index MATCH :fts)")
        params["fts"] = " OR ".join(f'"{t}"' for t in long_terms)
    keys = []
    for i, term in enumerate(terms):
        key = f"term{i}"
        keys.append(key)
        params[key] = term
        if term in short_terms:
            conditions.append(row_matches(key))
    # Also match a full CJK phrase when it contains spaces or punctuation.
    conditions.append(row_matches("query"))
    score = " + ".join(row_matches(k) for k in keys) or row_matches("query")
    # The group must enclose every OR; an unparenthesized OR would escape the scope.
    sql = f"""SELECT n.id, n.title, n.body, n.source, n.created_at FROM notes n
              WHERE n.project=:project AND ({" OR ".join(conditions)})
              ORDER BY ({score}) DESC, ({contains('title', 'query')}) DESC,
                       ({contains('body', 'query')}) DESC, n.created_at DESC, n.id LIMIT :limit"""
    with connect(home, "shared", readonly=True) as db:
        rows = db.execute(sql, params).fetchall()
    return [{"id": r["id"], "title": r["title"], "excerpt": _excerpt(r["body"], query, terms),
             "truncated": len(r["body"]) > EXCERPT_MAX, "source": r["source"],
             "created_at": r["created_at"]} for r in rows]


def propose(home, project, client, title, body):
    row = (uuid4().hex, slug(project), slug(client), bounded(title, "title", TITLE_MAX),
           bounded(body, "body", PROPOSAL_MAX), timestamp())
    with connect(home, "inbox") as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT count(*) FROM proposals").fetchone()[0] >= 100:
            raise ValueError("local review inbox is full")
        db.execute("INSERT INTO proposals VALUES(?,?,?,?,?,?)", row)
    return row[0]


def proposals(home):
    with connect(home, "inbox", readonly=True) as db:
        return [dict(r) for r in db.execute("SELECT * FROM proposals ORDER BY created_at,id")]


def review(home, record, accept=False):
    record = note_id(record)
    # Keep the inbox write lock while promoting. A retry after a crash is
    # idempotent because the accepted private note uses the proposal ID.
    with connect(home, "inbox") as inbox:
        inbox.execute("BEGIN IMMEDIATE")
        row = inbox.execute("SELECT * FROM proposals WHERE id=?", (record,)).fetchone()
        if not row:
            raise ValueError("proposal not found")
        if accept:
            with connect(home, "private") as db:
                db.execute("INSERT INTO notes VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                           (record, row["project"], row["title"], row["body"],
                            "proposal:" + row["client"], row["created_at"]))
        inbox.execute("DELETE FROM proposals WHERE id=?", (record,))
    return record
