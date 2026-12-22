"""Revision log for memory writes in the same SQLite transaction."""
import json
from contextlib import closing

from .privacy import PrivacyGatekeeper


def install(db):
    gate = PrivacyGatekeeper(redact_home_path=True)
    db.create_function("safe_text", 1, lambda value: gate.sanitize(value).text)
    db.create_function("revision_actor", 0, lambda: "")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS revisions(
            item TEXT, version INTEGER, actor TEXT, at TEXT, source TEXT,
            reason TEXT, data TEXT, reversible INTEGER, PRIMARY KEY(item,version)
        );
        CREATE TABLE IF NOT EXISTS render_pending(id INTEGER PRIMARY KEY);
        INSERT OR IGNORE INTO revisions
            SELECT id,1,origin,updated_at,source_session_id,'baseline',NULL,0 FROM memory_items
            WHERE NOT EXISTS (SELECT 1 FROM revisions WHERE item=memory_items.id);
    """)
    for event, reason in (("INSERT", "created"), ("UPDATE", "changed"), ("DELETE", "deleted")):
        ref = "old" if event == "DELETE" else "new"
        guard = ""
        if event == "UPDATE":
            guard = "WHEN " + " OR ".join(f"old.{field} IS NOT new.{field}" for field in
                                          ("status", "origin", "content", "importance", "superseded_by"))
        db.executescript(f"""
            CREATE TEMP TRIGGER revision_{event} AFTER {event} ON memory_items {guard}
            BEGIN
                INSERT INTO revisions VALUES(
                    {ref}.id, (SELECT coalesce(max(version),0)+1 FROM revisions WHERE item={ref}.id),
                    coalesce(nullif(revision_actor(),''),{ref}.origin),strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                    {ref}.source_session_id, '{reason}',
                    json_object('content',safe_text({ref}.content),'status',{ref}.status,'origin',{ref}.origin,
                                'importance',{ref}.importance,'superseded_by',{ref}.superseded_by),
                    safe_text({ref}.content)={ref}.content);
            END;
        """)


def _source_unavailable(db, item):
    from .lifecycle import marker
    sources = db.execute("""SELECT session FROM memory_evidence WHERE item=?
                            UNION SELECT source FROM revisions WHERE item=? AND source!=''""", (item, item))
    return any(db.execute("SELECT 1 FROM retired_sources WHERE marker=?", (marker(r[0]),)).fetchone()
               for r in sources)


def history(home, item):
    from .memory_consolidator import _open_mem_db
    with closing(_open_mem_db(home)) as db:
        db.execute("BEGIN")
        blocked = _source_unavailable(db, item)
        result = []
        prior = {}
        for row in db.execute("SELECT * FROM revisions WHERE item=? ORDER BY version", (item,)):
            data = json.loads(row["data"]) if row["data"] and not blocked else {}
            changes = {k: [prior.get(k), v] for k, v in data.items() if prior.get(k) != v}
            result.append({**dict(row), "data": data, "changes": changes,
                           "reversible": bool(row["reversible"] and not blocked)})
            prior = data
        return result


def undo(home, item, expected=None):
    from . import memory_consolidator as memory

    memory.absorb_obsidian_edits(home)
    with closing(memory._open_mem_db(home)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT * FROM revisions WHERE item=? ORDER BY version DESC LIMIT 2", (item,)).fetchall()
        if len(rows) < 2 or not all(r["reversible"] for r in rows):
            raise ValueError("missing or redacted revision")
        current, previous = rows
        if expected is not None and expected != current["version"]:
            raise ValueError("version changed")
        if current["reason"] == "deleted" or current["actor"] == "manual":
            raise ValueError("protected manual edit or deletion")
        if _source_unavailable(db, item):
            raise ValueError("source unavailable")
        old = json.loads(previous["data"])
        if old["status"] == "suspended" or json.loads(current["data"])["status"] == "suspended":
            raise ValueError("source requires review")
        if expected is None:
            return {"item": item, "expected_version": current["version"], "before": json.loads(current["data"]),
                    "after": old}
        db.create_function("revision_actor", 0, lambda: "undo")
        db.execute("""UPDATE memory_items SET content=?,norm_content=?,status=?,origin=?,importance=?,
                      superseded_by=?,updated_at=? WHERE id=?""",
                   (old["content"], memory._norm(old["content"]), old["status"], old["origin"],
                    old["importance"], old["superseded_by"], memory._now_iso(), item))
        db.execute("INSERT OR IGNORE INTO render_pending VALUES(1)")
    result = {"item": item, "version": expected + 1}
    try:
        memory.render_all_markdown(home)
    except OSError:
        result["warning"] = "Markdown rebuild pending"
    return result
