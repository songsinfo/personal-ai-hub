"""Proactive local due-date reminder scanner over Obsidian Markdown notes."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from . import auth_policy, obsidian_index, query_logger, store
from .privacy import PrivacyGatekeeper

DEFAULT_LEAD_DAYS = 7
DEFAULT_OVERDUE_DAYS = 3
DEFAULT_CHECK_INTERVAL_SEC = 3600

_DONE_TASK_RE = re.compile(r"^\s*(?:[-*+]\s+)?\[[xX]\]")
_STRUCK_RE = re.compile(r"~~.*~~")
_DATE_RE = re.compile(
    r"(?<!\d)(20\d{2})[-/.年](0?[1-9]|1[0-2])[-/.月](0?[1-9]|[12]\d|3[01])(?:[日号])?(?!\d)"
)
_DUE_KEYWORD_RE = re.compile(
    r"(?:到期|截止|续费|保号|提醒|最晚|deadline|due\b|expires?\b|renew(?:al)?\b|📅|📆)",
    re.IGNORECASE,
)

REMINDERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS sent_reminders (
    dedup_key TEXT PRIMARY KEY,
    due_date TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
"""


def _open_db(home: Path) -> sqlite3.Connection:
    home = auth_policy.ensure_outside_repo(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(home / "reminders.sqlite3"), timeout=store.BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    with conn:
        mode = "wal" if store.supports_safe_wal(sqlite3.sqlite_version_info) else "delete"
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.executescript(REMINDERS_SCHEMA)
    return conn


def _parse_date(m: re.Match[str]) -> dt.date | None:
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _clean_line(line: str) -> str:
    txt = re.sub(r"^\s*(?:[-*+]\s+)?(?:\[\s\]\s*)?", "", line)
    txt = re.sub(r"\s+", " ", txt).strip(" |-")
    return txt[:160]


def scan_due_items(
    roots: list[str],
    *,
    today: dt.date | None = None,
    lead_days: int = DEFAULT_LEAD_DAYS,
    overdue_days: int = DEFAULT_OVERDUE_DAYS,
) -> list[dict[str, Any]]:
    """Scan non-private Obsidian .md files for lines containing due keywords and dates in window."""
    if not roots:
        return []
    ref_day = today or dt.date.today()
    items: list[dict[str, Any]] = []
    seen_fp: set[str] = set()

    for _root_str, rel, fp in obsidian_index._iter_markdown_files(roots):
        try:
            with fp.open("rb") as f:
                raw = f.read(obsidian_index.MAX_FILE_BYTES)
            decoded = raw.decode("utf-8-sig", errors="replace").replace("\x00", "")
        except OSError:
            continue
        is_private, body = obsidian_index._parse_frontmatter(decoded)
        if is_private:
            continue
        title = fp.stem[: store.TITLE_MAX]
        in_fence = False
        for lineno, line in enumerate(body.splitlines(), start=1):
            if obsidian_index._FENCE_RE.match(line):
                in_fence = not in_fence
                continue
            if in_fence or not line.strip():
                continue
            if _DONE_TASK_RE.match(line) or _STRUCK_RE.search(line):
                continue
            if not _DUE_KEYWORD_RE.search(line):
                continue
            dates = [d for m in _DATE_RE.finditer(line) if (d := _parse_date(m)) is not None]
            if not dates:
                continue
            # Use the latest valid date on the line when multiple dates appear (e.g. start + due).
            due = max(dates)
            days_left = (due - ref_day).days
            if days_left > lead_days or days_left < -overdue_days:
                continue
            cleaned = _clean_line(line)
            fp_hash = hashlib.sha256(f"{rel}|{due.isoformat()}|{cleaned}".encode("utf-8")).hexdigest()[:16]
            if fp_hash in seen_fp:
                continue
            seen_fp.add(fp_hash)
            stage = "day0" if days_left <= 0 else "lead"
            items.append(
                {
                    "fingerprint": fp_hash,
                    "dedup_key": f"{fp_hash}:{stage}",
                    "due_date": due.isoformat(),
                    "days_left": days_left,
                    "title": title,
                    "rel_path": rel,
                    "line": lineno,
                    "text": cleaned,
                }
            )

    items.sort(key=lambda x: (x["days_left"], x["due_date"], x["rel_path"], x["line"]))
    return items


def filter_unsent(home: Path, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        return []
    conn = _open_db(home)
    try:
        rows = conn.execute("SELECT dedup_key FROM sent_reminders").fetchall()
        sent = {r["dedup_key"] for r in rows}
    finally:
        conn.close()
    return [it for it in items if it["dedup_key"] not in sent]


def mark_sent(home: Path, items: list[dict[str, Any]]) -> int:
    if not items:
        return 0
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    conn = _open_db(home)
    try:
        with conn:
            for it in items:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sent_reminders(dedup_key, due_date, rel_path, sent_at)
                    VALUES(?,?,?,?)
                    """,
                    (it["dedup_key"], it["due_date"], it["rel_path"], now),
                )
    finally:
        conn.close()
    return len(items)


def reset_sent(home: Path) -> int:
    conn = _open_db(home)
    try:
        with conn:
            cur = conn.execute("DELETE FROM sent_reminders")
            return int(cur.rowcount or 0)
    finally:
        conn.close()


def format_reminder_message(
    items: list[dict[str, Any]],
    *,
    cfg: auth_policy.RuntimeConfig | None = None,
) -> str:
    if not items:
        return ""
    lines = ["⏰ 到期事项提醒："]
    for it in items:
        d = it["days_left"]
        if d < 0:
            tag = f"已过期 {-d} 天"
        elif d == 0:
            tag = "今天到期"
        else:
            tag = f"{d} 天后到期"
        lines.append(f"• [{tag} | {it['due_date']}] ({it['title']}) {it['text']}")
    text = "\n".join(lines)
    if cfg is not None:
        gatekeeper = PrivacyGatekeeper(
            redact_home_path=cfg.privacy.redact_home_path,
            global_aliases=cfg.privacy.global_aliases,
        )
        text = gatekeeper.sanitize(text).text
    return text


def check_and_notify(
    home: Path,
    *,
    lead_days: int = DEFAULT_LEAD_DAYS,
    overdue_days: int = DEFAULT_OVERDUE_DAYS,
    dry_run: bool = False,
    include_sent: bool = False,
    today: dt.date | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Scan Obsidian due dates, filter already-sent items, and optionally push to paired Telegram owner(s)."""
    cfg = auth_policy.load_runtime_config(home, include_env=True)
    all_due = scan_due_items(
        cfg.sources.obsidian_dirs,
        today=today,
        lead_days=lead_days,
        overdue_days=overdue_days,
    )
    pending = all_due if include_sent else filter_unsent(home, all_due)
    message = format_reminder_message(pending, cfg=cfg)
    result: dict[str, Any] = {
        "due_count": len(all_due),
        "pending_count": len(pending),
        "items": pending,
        "message": message,
        "sent_to": [],
        "dry_run": dry_run,
    }
    if dry_run or not pending:
        return result

    token = cfg.telegram.bot_token.strip()
    owners = sorted(auth_policy.get_telegram_owners(home))
    if not token or not owners:
        result["note"] = "telegram_not_configured_or_unpaired"
        return result

    base_url = f"https://api.telegram.org/bot{token}"
    client_kwargs: dict[str, Any] = {"base_url": base_url, "timeout": 20.0}
    if transport is not None:
        client_kwargs["transport"] = transport
    elif cfg.telegram.proxy_url.strip():
        client_kwargs["proxy"] = cfg.telegram.proxy_url.strip()

    sent_to: list[int] = []
    with httpx.Client(**client_kwargs) as client:
        for chat_id in owners:
            resp = client.post("/sendMessage", json={"chat_id": chat_id, "text": message})
            if not resp.is_success:
                raise RuntimeError(f"Telegram sendMessage returned HTTP {resp.status_code}")
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(str(data.get("description") or "Telegram API error"))
            sent_to.append(chat_id)

    mark_sent(home, pending)
    result["sent_to"] = sent_to
    query_logger.log_query_event(
        home,
        surface="reminder",
        action="push_due_reminders",
        count=len(pending),
        sent_to_count=len(sent_to),
    )
    return result
