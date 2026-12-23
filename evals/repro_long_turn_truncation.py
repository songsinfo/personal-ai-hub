"""Offline replay of the pre-7aef2b0 storage cut and today's read paths."""

import json
import shutil
import sys
from contextlib import closing
from pathlib import Path
from tempfile import gettempdir
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import personal_ai_hub
from personal_ai_hub.privacy import PrivacyGatekeeper

SID = "claude:demo"
TAIL = "TAIL_DECISION_MARKER_7AEF"
check = TestCase()


def write_source(path, text):
    with path.open("w", encoding="utf-8") as stream:
        for role, content in (("user", "Review the change"), ("assistant", text)):
            row = {"type": role, "cwd": str(path.parent), "timestamp": "2026-01-10T01:00:00Z",
                   "message": {"content": content}}
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def inspect_turn(home, expected, raw_chars):
    from personal_ai_hub import episodes, handoff

    truncated = raw_chars != len(expected)
    with closing(episodes.open_episodes_db(home)) as db:
        row = db.execute("SELECT content, raw_chars FROM turns WHERE session_id=? AND turn_index=1", (SID,)).fetchone()
        check.assertEqual(tuple(row), (expected, raw_chars))
        fts_hits = db.execute("SELECT count(*) FROM turns_fts WHERE turns_fts MATCH ?", (f'"{TAIL}"',)).fetchone()[0]
    hits = episodes.search_sessions(home, TAIL, project="alpha", auto_sync=False)
    check.assertEqual(fts_hits, int(TAIL in expected))
    check.assertEqual([(h["session_id"], h["turn_index"]) for h in hits], [(SID, 1)] if TAIL in expected else [])
    if hits:
        check.assertIn(TAIL, hits[0]["excerpt"])
        check.assertFalse(hits[0]["storage_truncated"])

    offset = 0
    pages = []
    while True:
        page = episodes.get_session_turns(home, SID, turn_index=1, last_n=1, char_offset=offset, auto_sync=False)
        turn = page["turns"][0]
        check.assertEqual(turn["stored_chars"], len(expected))
        check.assertEqual(turn["original_chars"], None if raw_chars == -1 else raw_chars)
        check.assertIs(turn["storage_truncated"], truncated)
        check.assertEqual(turn["char_offset"], offset)
        check.assertEqual(len(turn["content"]), min(12_000, len(expected) - offset))
        check.assertEqual(turn["returned_chars"], len(turn["content"]))
        pages.append(turn["content"])
        offset += len(turn["content"])
        check.assertIs(turn["has_more"], offset < len(expected))
        check.assertEqual(turn["next_offset"], offset if turn["has_more"] else None)
        if not turn["has_more"]:
            break
        offset = turn["next_offset"]
    check.assertEqual("".join(pages), expected)

    package = handoff.prepare_handoff(home, "alpha", session_id=SID)
    reasons = [item["reason"] for item in package["omitted"]]
    check.assertEqual(package["status"], "incomplete" if truncated else "ready")
    check.assertCountEqual(reasons, ["shortened", "storage_truncated"] if truncated else ["shortened"])
    in_handoff = any(TAIL in section["text"] for section in package["sections"])
    check.assertEqual(in_handoff, TAIL in expected)
    return {"stored_chars": turn["stored_chars"], "raw_chars": row["raw_chars"],
            "original_chars": turn["original_chars"], "storage_truncated": turn["storage_truncated"],
            "fts_hits": fts_hits, "search_hits": len(hits), "pages": len(pages),
            "last_has_more": turn["has_more"], "handoff": package["status"],
            "tail_in_handoff": in_handoff, "omitted": reasons}


def replay(home, source):
    from personal_ai_hub import episodes

    roots = {"claude": source.parent}
    text = "背景材料。" * 3000 + TAIL
    write_source(source, text)
    episodes.sync_episodes(home, roots=roots)

    # Reuse the indexed source and triggers. Recreate only the legacy cut and missing
    # length column, keeping the full JSONL and its mtime/size unchanged for reindexing.
    prefix = PrivacyGatekeeper(redact_home_path=False).sanitize(text).text[:8000]
    with closing(episodes.open_episodes_db(home)) as db, db:
        db.execute("UPDATE turns SET content=? WHERE session_id=? AND turn_index=1", (prefix, SID))
        db.execute("ALTER TABLE turns DROP COLUMN raw_chars")
        db.execute("UPDATE episode_sources SET parser_version=1")
        db.execute("PRAGMA user_version=0")
        stored, tail_at = db.execute("SELECT length(content), instr(content, ?) FROM turns WHERE turn_index=1",
                                     (TAIL,)).fetchone()
        check.assertEqual((stored, tail_at), (8000, 0))
    result = {"input_chars": len(text), "legacy_simulated": {"stored_chars": stored, "tail": bool(tail_at)}}
    result["after_migration"] = inspect_turn(home, prefix, -1)
    check.assertEqual(episodes.sync_episodes(home, roots=roots)["updated_sessions"], 1)
    result["after_reindex"] = inspect_turn(home, text, len(text))

    huge = "背景材料。" * 50_000 + TAIL
    write_source(source, huge)
    episodes.sync_episodes(home, roots=roots, force=True)
    result["over_cap"] = inspect_turn(home, huge[:250_000], len(huge))
    return result


def main():
    root = Path(gettempdir()).resolve() / f"pah-long-turn-{uuid4().hex}"
    if root.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Choose a system temporary directory outside the repository")
    # Inherit the Windows temp directory ACL, including the sandbox identity.
    root.mkdir(mode=0o777 if sys.platform == "win32" else 0o700)
    try:
        home = root / "hub"
        home.mkdir()
        source = root / "alpha" / "demo.jsonl"
        source.parent.mkdir()

        # Keep Pydantic and HTTP clients out of this process. Only supply the temporary
        # project config and DB opener normally supplied by the memory engine.
        def temp_home(path):
            check.assertEqual(path.resolve(), home)
            return home

        cfg = SimpleNamespace(sources=SimpleNamespace(projects={"alpha": str(source.parent)}),
                              privacy=SimpleNamespace(global_aliases={}))
        policy = SimpleNamespace(ensure_outside_repo=temp_home, load_runtime_config=lambda *a, **kw: cfg)
        memory = SimpleNamespace()
        with patch.dict(vars(personal_ai_hub)), patch.dict(sys.modules, {
            "personal_ai_hub.auth_policy": policy,
            "personal_ai_hub.memory_consolidator": memory,
        }):
            from personal_ai_hub import episodes

            memory._open_mem_db = episodes.open_episodes_db
            report = replay(home, source)
    finally:
        shutil.rmtree(root)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
