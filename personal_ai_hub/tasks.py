"""Lightweight local SQLite task store for wait-then-background routed ask execution."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from . import auth_policy, router, store
from .privacy import PrivacyGatekeeper

DEFAULT_WAIT_SECONDS = 20.0
MAX_WAIT_SECONDS = 45.0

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
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_routed_tasks_created ON routed_tasks(created_at DESC);
"""


def _open_db(home: Path) -> sqlite3.Connection:
    home = auth_policy.ensure_outside_repo(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(home / "tasks.sqlite3"), timeout=store.BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    with conn:
        mode = "wal" if store.supports_safe_wal(sqlite3.sqlite_version_info) else "delete"
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.executescript(TASKS_SCHEMA)
    return conn


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out: dict[str, Any] = {
        "task_id": row["task_id"],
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


def get_task(home: Path, task_id: str) -> dict[str, Any]:
    tid = task_id.strip()
    if not tid:
        raise ValueError("task_id is required")
    conn = _open_db(home)
    try:
        row = conn.execute("SELECT * FROM routed_tasks WHERE task_id=?", (tid,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"task_id": tid, "status": "not_found", "error": f"Unknown task_id: {tid}"}
    return _row_to_dict(row)


def list_tasks(home: Path, *, limit: int = 10) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 50))
    conn = _open_db(home)
    try:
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

    task_id = f"tsk_{uuid4().hex[:12]}"
    now = _now_iso()
    conn = _open_db(home)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO routed_tasks(task_id, status, question, project, created_at, updated_at)
                VALUES(?,?,?,?,?,?)
                """,
                (task_id, "running", clean_q[:500], project, now, now),
            )
    finally:
        conn.close()

    done = threading.Event()
    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            res = router.ask(
                home,
                question,
                project=project,
                dry_run=False,
                cfg=eff_cfg,
                transport=transport,
            )
            answer = gatekeeper.sanitize(str(res.get("answer") or "")).text
            res["answer"] = answer
            res["task_id"] = task_id
            status = str(res.get("status") or "completed")
            route = res.get("route") or {}
            ctx = res.get("context") or {}
            ep_id = str(res.get("episode_session_id") or "")
            c = _open_db(home)
            try:
                with c:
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
            err_text = gatekeeper.sanitize(str(exc)).text[:500]
            c = _open_db(home)
            try:
                with c:
                    c.execute(
                        "UPDATE routed_tasks SET status='failed', error=?, updated_at=? WHERE task_id=?",
                        (err_text, _now_iso(), task_id),
                    )
            finally:
                c.close()
            box["result"] = {"task_id": task_id, "status": "failed", "error": err_text}
        finally:
            done.set()

    thread = threading.Thread(target=_worker, name=f"pah-{task_id}", daemon=True)
    thread.start()

    clamped_wait = max(0.0, min(float(wait_sec), MAX_WAIT_SECONDS))
    if done.wait(timeout=clamped_wait):
        return box["result"]

    return {
        "task_id": task_id,
        "status": "running",
        "message": (
            f"Task {task_id} is still running in the background. "
            "Call get_task_result(task_id) in a few seconds to retrieve the final answer."
        ),
    }
