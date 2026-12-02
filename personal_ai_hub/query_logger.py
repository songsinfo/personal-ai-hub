"""Multi-process-safe structured query & tool-call logger for troubleshooting."""

from __future__ import annotations

import json
import os
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import auth_policy
from .privacy import PrivacyGatekeeper

MAX_QUERY_LOG_BYTES = 5 * 1024 * 1024


def log_query_event(home: Path, *, surface: str, action: str, **fields: Any) -> None:
    """Append one redacted JSONL trace line to <log_dir>/query.log without holding file locks on Windows."""
    with suppress(Exception):
        log_dir = auth_policy.resolve_log_dir(home)
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        log_path = log_dir / "query.log"

        if log_path.is_file() and log_path.stat().st_size >= MAX_QUERY_LOG_BYTES:
            bak = log_dir / "query.log.1"
            with suppress(OSError):
                bak.unlink(missing_ok=True)
                log_path.replace(bak)

        gk = PrivacyGatekeeper(redact_home_path=False)
        clean_fields: dict[str, Any] = {}
        for k, v in fields.items():
            if isinstance(v, str):
                clean_fields[k] = gk.sanitize(v).text[:500]
            elif isinstance(v, list):
                clean_fields[k] = [
                    gk.sanitize(x).text[:160] if isinstance(x, str) else x for x in v[:10]
                ]
            else:
                clean_fields[k] = v

        record = {
            "ts": datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds"),
            "surface": surface,
            "action": action,
            **clean_fields,
        }
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)


def tail_query_logs(home: Path, limit: int = 30) -> dict[str, Any]:
    log_dir = auth_policy.resolve_log_dir(home)
    qpath = log_dir / "query.log"
    dpath = log_dir / "daemon.log"
    entries: list[Any] = []
    if qpath.is_file():
        lines = qpath.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, int(limit)) :]
        for ln in lines:
            try:
                entries.append(json.loads(ln))
            except json.JSONDecodeError:
                entries.append(ln)
    return {
        "log_dir": str(log_dir),
        "query_log": str(qpath),
        "daemon_log": str(dpath),
        "recent_queries": entries,
    }
