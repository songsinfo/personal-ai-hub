"""Markdown mirror view (<home>/vault/) preserving private / shared / revoked / inbox boundaries."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from . import auth_policy, store

_FRONTMATTER_BLOCK = re.compile(
    r"\A---\n(?P<meta>[\s\S]*?)\n---\n# (?P<title>[^\n]+)\n\n(?P<body>[\s\S]*)\Z"
)


def _content_digest(title: str, body: str) -> str:
    return hashlib.sha256((title + "\0" + body.replace("\r\n", "\n")).encode("utf-8")).hexdigest()


def _render_note_md(visibility: str, row: dict[str, Any]) -> str:
    meta_lines = [
        "---",
        f"id: {row['id']}",
        f"project: {row['project']}",
        f"visibility: {visibility}",
        f"created_at: {row['created_at']}",
    ]
    if visibility == "private":
        meta_lines.append(f"base_sha256: {_content_digest(row['title'], row['body'])}")
    if "source" in row:
        meta_lines.append(f"source: {row['source']}")
    if "client" in row:
        meta_lines.append(f"client: {row['client']}")
    meta_lines.append("---")
    return "\n".join(meta_lines) + f"\n# {row['title']}\n\n{row['body']}\n"


def _parse_private_md(md_text: str) -> tuple[str, str, str | None] | None:
    normalized = md_text.replace("\r\n", "\n")
    m = _FRONTMATTER_BLOCK.match(normalized)
    if not m:
        return None
    title = m.group("title").strip()
    body = m.group("body")
    if body.endswith("\n"):
        body = body[:-1]
    base = re.search(r"^base_sha256: ([0-9a-f]{64})$", m.group("meta"), re.MULTILINE)
    return title, body, base[1] if base else None


def _write_restricted(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def sync_vault(home: Path, *, import_private_edits: bool = True) -> dict[str, int]:
    """Synchronize SQLite stores with <home>/vault/{private,shared,inbox}/ while preserving isolation."""
    auth_policy.ensure_outside_repo(home)
    vault_root = home / "vault"
    priv_root = vault_root / "private"
    shar_root = vault_root / "shared"
    inbx_root = vault_root / "inbox"

    for folder in (priv_root, shar_root, inbx_root):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    imported_private = 0
    conflicts: list[Path] = []
    expected_priv: set[Path] = set()
    # Serialize imports with CLI edits. Commit each import before replacing its mirror.
    for row in store.list_notes(home, "private"):
        target = priv_root / row["project"] / f"{row['id']}.md"
        expected_priv.add(target.resolve())
        old_text = target.read_text(encoding="utf-8") if target.exists() else None
        if import_private_edits and old_text is not None:
            parsed = _parse_private_md(old_text)
            if not parsed:
                conflicts.append(target)
                continue
            title, body, base = parsed
            file_hash = _content_digest(title, body)
            with store.connect(home, "private") as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT * FROM notes WHERE id=?", (row["id"],)).fetchone()
                if current is None:
                    continue
                row = dict(current)
                db_hash = _content_digest(row["title"], row["body"])
                if file_hash != db_hash and file_hash != base:
                    if db_hash != base:
                        conflicts.append(target)
                        continue
                    row["title"] = store.bounded(title, "title", store.TITLE_MAX)
                    row["body"] = store.bounded(body, "body", 4000)
                    db.execute("UPDATE notes SET title=:title, body=:body WHERE id=:id", row)
                    imported_private += 1
        rendered = _render_note_md("private", row)
        if rendered.replace("\r\n", "\n") != old_text:
            _write_restricted(target, rendered)
    for md_file in list(priv_root.rglob("*.md")):
        if store.IDENT.fullmatch(md_file.stem) and md_file.resolve() not in expected_priv:
            md_file.unlink()

    # 2. Export published notes -> vault/shared/<project>/<id>.md (revoked notes are deleted immediately)
    expected_shar: set[Path] = set()
    removed_revoked = 0
    with store.connect(home, "shared") as db:
        # A concurrent revoke must never be followed by a stale export of the removed row.
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute("SELECT * FROM notes"):
            target = shar_root / row["project"] / f"{row['id']}.md"
            expected_shar.add(target.resolve())
            _write_restricted(target, _render_note_md("published", dict(row)))
        for md_file in shar_root.rglob("*.md"):
            if store.IDENT.fullmatch(md_file.stem) and md_file.resolve() not in expected_shar:
                md_file.unlink()
                removed_revoked += 1

    # 3. Export inbox proposals -> vault/inbox/<project>/<id>.md
    inbox_items = store.proposals(home)
    expected_inbx: set[Path] = set()
    for row in inbox_items:
        target = inbx_root / row["project"] / f"{row['id']}.md"
        expected_inbx.add(target.resolve())
        _write_restricted(target, _render_note_md("pending_inbox", row))
    for md_file in list(inbx_root.rglob("*.md")):
        if store.IDENT.fullmatch(md_file.stem) and md_file.resolve() not in expected_inbx:
            md_file.unlink()

    if conflicts:
        raise ValueError("private note conflict, reconcile Markdown and CLI edits: " + ", ".join(map(str, conflicts)))
    return {
        "private_files": len(expected_priv),
        "shared_files": len(expected_shar),
        "inbox_files": len(expected_inbx),
        "imported_private_edits": imported_private,
        "removed_revoked_shared_files": removed_revoked,
    }
