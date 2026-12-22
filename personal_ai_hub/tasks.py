"""Lightweight local SQLite task store for wait-then-background routed ask execution."""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import time
from contextlib import closing
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from . import auth_policy, router, store
from .privacy import PrivacyGatekeeper

DEFAULT_WAIT_SECONDS = 20.0
MAX_WAIT_SECONDS = 45.0
LEASE_SECONDS = 60
MAX_WORKERS = 4
MAX_QUEUED = 8
DEADLINE_SECONDS = 600

TASKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS routed_tasks (
    task_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    question TEXT NOT NULL,
    project TEXT,
    agent TEXT,
    route_json TEXT NOT NULL DEFAULT '{}',
    context_json TEXT NOT NULL DEFAULT '{}',
    answer TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    episode_session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    owner TEXT, retryable INTEGER DEFAULT 0, deadline REAL
);
CREATE TABLE IF NOT EXISTS task_attempts (
    attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, worker TEXT NOT NULL,
    heartbeat REAL NOT NULL, lease_until REAL NOT NULL, status TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_attempt ON task_attempts(task_id) WHERE status='running';
CREATE INDEX IF NOT EXISTS idx_routed_tasks_created ON routed_tasks(created_at DESC);
"""


def _open_db(home: Path) -> sqlite3.Connection:
    home = auth_policy.ensure_outside_repo(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(home / "tasks.sqlite3"), timeout=store.BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
            mode = "wal" if store.supports_safe_wal(sqlite3.sqlite_version_info) else "delete"
            conn.execute(f"PRAGMA journal_mode={mode}")
            with conn:
                conn.executescript("BEGIN IMMEDIATE;\n" + TASKS_SCHEMA)
                fields = {r[1] for r in conn.execute("PRAGMA table_info(routed_tasks)")}
                if "attempt_id" not in fields:
                    conn.execute("ALTER TABLE routed_tasks ADD COLUMN attempt_id TEXT")
                for name, definition in (("owner", "TEXT"), ("retryable", "INTEGER DEFAULT 0"), ("deadline", "REAL")):
                    if name not in fields:
                        conn.execute(f"ALTER TABLE routed_tasks ADD COLUMN {name} {definition}")
                conn.execute("PRAGMA user_version=1")
        return conn
    except BaseException:
        conn.close()
        raise


def _expire(db):
    with db:
        now = time.time()
        db.execute("UPDATE task_attempts SET status='unknown' WHERE status IN ('running','queued') AND lease_until<=?",
                   (now,))
        db.execute("""UPDATE routed_tasks SET status=CASE WHEN status='queued' THEN 'timed_out' ELSE 'unknown' END
                      WHERE status IN ('running','queued') AND deadline<=?""", (now,))
        db.execute("""UPDATE task_attempts SET status='unknown' WHERE status IN ('running','queued')
                      AND attempt_id IN (SELECT attempt_id FROM routed_tasks WHERE status IN ('timed_out','unknown'))""")
        db.execute("""UPDATE routed_tasks SET status='unknown', updated_at=? WHERE status IN ('running','queued')
                      AND NOT EXISTS (SELECT 1 FROM task_attempts a WHERE a.attempt_id=routed_tasks.attempt_id
                                      AND a.status IN ('running','queued'))""", (_now_iso(),))


def _heartbeat(home, attempt_id, done):
    while not done.wait(LEASE_SECONDS / 3):
        try:
            with closing(_open_db(home)) as db, db:
                _expire(db)
                now = time.time()
                if not db.execute("""UPDATE task_attempts SET heartbeat=?, lease_until=?
                                     WHERE attempt_id=? AND status IN ('running','queued') AND lease_until>?""",
                                  (now, now + LEASE_SECONDS, attempt_id, now)).rowcount:
                    return
        except sqlite3.OperationalError:
            continue


def _finish_attempt(db, attempt_id, status):
    return db.execute("""UPDATE task_attempts SET status=?
                         WHERE attempt_id=? AND status='running' AND lease_until>?
                         AND EXISTS (SELECT 1 FROM routed_tasks t WHERE t.attempt_id=task_attempts.attempt_id
                                     AND t.task_id=task_attempts.task_id AND t.status='running' AND (t.deadline IS NULL OR t.deadline>?))""",
                      (status, attempt_id, time.time(), time.time())).rowcount == 1


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out: dict[str, Any] = {
        "task_id": row["task_id"],
        "attempt_id": row["attempt_id"],
        "status": row["status"],
        "question": row["question"],
        "project": row["project"],
        "agent": row["agent"],
        "route": json.loads(row["route_json"] or "{}"),
        "context": json.loads(row["context_json"] or "{}"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if row["answer"]:
        out["answer"] = row["answer"]
    if row["error"]:
        out["error"] = row["error"]
    if row["episode_session_id"]:
        out["episode_session_id"] = row["episode_session_id"]
    return out


def get_task(home: Path, task_id: str, *, owner=None) -> dict[str, Any]:
    tid = task_id.strip()
    if not tid:
        raise ValueError("task_id is required")
    conn = _open_db(home)
    try:
        _expire(conn)
        row = conn.execute("SELECT * FROM routed_tasks WHERE task_id=?", (tid,)).fetchone()
    finally:
        conn.close()
    if row is None or (owner is not None and row["owner"] != owner):
        return {"task_id": tid, "status": "not_found", "error": f"Unknown task_id: {tid}"}
    return _row_to_dict(row)


def list_tasks(home: Path, *, limit: int = 10) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 50))
    conn = _open_db(home)
    try:
        _expire(conn)
        rows = conn.execute(
            "SELECT * FROM routed_tasks ORDER BY created_at DESC LIMIT ?",
            (lim,),
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_dict(r) for r in rows]


def submit_routed_task(
    home: Path,
    question: str,
    *,
    project: str | None = None,
    dry_run: bool = False,
    wait_sec: float = DEFAULT_WAIT_SECONDS,
    cfg: auth_policy.RuntimeConfig | None = None,
    transport: httpx.BaseTransport | None = None,
    retry_id: str | None = None,
    owner: str = "local",
    scoped: bool = False,
) -> dict[str, Any]:
    """Run router.ask; return immediately if finished within wait_sec, else continue in background."""
    if dry_run:
        return router.ask(home, question, project=project, dry_run=True, cfg=cfg, transport=transport)

    eff_cfg = cfg or auth_policy.load_runtime_config(home, include_env=True)
    gatekeeper = PrivacyGatekeeper(
        redact_home_path=eff_cfg.privacy.redact_home_path,
        global_aliases=eff_cfg.privacy.global_aliases,
    )
    clean_q = gatekeeper.sanitize(question.strip()).text
    if not clean_q:
        raise ValueError("question cannot be empty")

    task_id = retry_id or f"tsk_{uuid4().hex[:12]}"
    attempt_id = uuid4().hex
    now = _now_iso()
    conn = _open_db(home)
    try:
        _expire(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT count(*) FROM routed_tasks WHERE status IN ('queued','running')").fetchone()[0]
            if active >= MAX_WORKERS + MAX_QUEUED:
                return {"status": "busy"}
            started = time.time()
            deadline = started + DEADLINE_SECONDS
            if retry_id:
                changed = conn.execute("""UPDATE routed_tasks SET status='queued',attempt_id=?,updated_at=?,deadline=?,
                                          error='',answer='',route_json='{}',context_json='{}',episode_session_id=''
                                          WHERE task_id=? AND owner=? AND retryable=1 AND status IN
                                          ('failed','unknown','interrupted','cancelled','timed_out')""",
                                       (attempt_id, now, deadline, task_id, owner)).rowcount
                if not changed:
                    raise ValueError("task cannot be retried")
            else:
                conn.execute("""INSERT INTO routed_tasks(task_id,status,question,project,created_at,updated_at,
                                attempt_id,owner,retryable,deadline) VALUES(?,'queued',?,?,?,?,?,?,?,?)""",
                             (task_id, clean_q[:500], project, now, now, attempt_id, owner,
                              int(clean_q == question and len(question) <= 500), deadline))
            conn.execute("INSERT INTO task_attempts VALUES(?,?,?,?,?,?)",
                         (attempt_id, task_id, str(os.getpid()), started, started + LEASE_SECONDS, "queued"))
    finally:
        conn.close()

    done = threading.Event()
    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            while True:
                with closing(_open_db(home)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT status FROM routed_tasks WHERE attempt_id=?", (attempt_id,)).fetchone()
                    if not row or row[0] != "queued" or time.time() >= deadline:
                        return
                    running = db.execute("SELECT count(*) FROM routed_tasks WHERE status='running'").fetchone()[0]
                    if running < MAX_WORKERS:
                        if not db.execute("""UPDATE task_attempts SET status='running' WHERE attempt_id=?
                                              AND status='queued' AND lease_until>?""", (attempt_id, time.time())).rowcount:
                            return
                        db.execute("UPDATE routed_tasks SET status='running' WHERE attempt_id=?", (attempt_id,))
                        break
                time.sleep(0.25)
            if scoped:
                from . import executors
                auth_policy.require_grant(home, owner, project, "delegate.run")
                agent = eff_cfg.router.provider
                if agent not in ("deepseek", "openai"):
                    raise ValueError("scoped delegation requires a configured API provider")
                decision = {"agent": agent, "mode": "chat", "project": project}
                res = executors.execute_routed_task(home, eff_cfg, decision, clean_q, "", transport=transport)
                res.update(status="completed", route=decision)
            else:
                if owner not in ("local", "legacy"):
                    with auth_policy.connect_auth(home, readonly=True) as auth:
                        token = auth.execute("SELECT allowed_projects FROM client_tokens WHERE id=? AND revoked_at IS NULL",
                                             (owner,)).fetchone()
                    if not token or "assistant" not in json.loads(token[0]):
                        raise PermissionError("delegation no longer authorized")
                res = router.ask(home, question, project=project, dry_run=False, cfg=eff_cfg, transport=transport)
            answer = gatekeeper.sanitize(str(res.get("answer") or "")).text
            res["answer"] = answer
            res["task_id"] = task_id
            res["attempt_id"] = attempt_id
            status = str(res.get("status") or "completed")
            route = res.get("route") or {}
            ctx = res.get("context") or {}
            ep_id = str(res.get("episode_session_id") or "")
            c = _open_db(home)
            try:
                with c:
                    if not _finish_attempt(c, attempt_id, status):
                        return
                    c.execute(
                        """
                        UPDATE routed_tasks
                        SET status=?, agent=?, project=?, route_json=?, context_json=?,
                            answer=?, episode_session_id=?, updated_at=?
                        WHERE task_id=?
                        """,
                        (
                            status,
                            str(route.get("agent") or ""),
                            route.get("project"),
                            json.dumps(route, ensure_ascii=False),
                            json.dumps(ctx, ensure_ascii=False),
                            answer,
                            ep_id,
                            _now_iso(),
                            task_id,
                        ),
                    )
            finally:
                c.close()
            box["result"] = res
        except Exception as exc:
            err_text = "delegation failed" if scoped else gatekeeper.sanitize(str(exc)).text[:500]
            c = _open_db(home)
            try:
                with c:
                    if not _finish_attempt(c, attempt_id, "failed"):
                        return
                    c.execute(
                        "UPDATE routed_tasks SET status='failed', error=?, updated_at=? WHERE task_id=?",
                        (err_text, _now_iso(), task_id),
                    )
            finally:
                c.close()
            box["result"] = {"task_id": task_id, "status": "failed", "error": err_text}
        finally:
            done.set()

    thread = threading.Thread(target=_worker, name=f"pah-{task_id}", daemon=not retry_id)
    threading.Thread(target=_heartbeat, args=(home, attempt_id, done), daemon=True).start()
    thread.start()

    clamped_wait = max(0.0, min(float(wait_sec), MAX_WAIT_SECONDS))
    if done.wait(timeout=clamped_wait):
        return box.get("result") or get_task(home, task_id)

    current = get_task(home, task_id, owner=owner)
    if current["status"] not in ("queued", "running"):
        return current
    return {
        "task_id": task_id,
        "attempt_id": attempt_id,
        "status": current["status"],
        "message": (
            f"Task {task_id} is pending in the background. "
            "Call get_task_result(task_id) in a few seconds to retrieve the final answer."
        ),
    }


def cancel(home, tid):
    with closing(_open_db(home)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,attempt_id FROM routed_tasks WHERE task_id=?", (tid,)).fetchone()
        if not row or row["status"] not in ("queued", "running"):
            raise ValueError("no active task")
        status = "cancelled" if row["status"] == "queued" else "unknown"
        db.execute("UPDATE task_attempts SET status=? WHERE attempt_id=?", (status, row["attempt_id"]))
        db.execute("UPDATE routed_tasks SET status=?,updated_at=? WHERE task_id=?", (status, _now_iso(), tid))
    return {"task_id": tid, "status": status, "stop_confirmed": status == "cancelled"}


def retry(home, tid):
    with closing(_open_db(home)) as db:
        row = db.execute("SELECT * FROM routed_tasks WHERE task_id=? AND owner='local'", (tid,)).fetchone()
        if not row:
            raise ValueError("local task not found")
    return submit_routed_task(home, row["question"], project=row["project"], retry_id=tid,
                              wait_sec=MAX_WAIT_SECONDS)
