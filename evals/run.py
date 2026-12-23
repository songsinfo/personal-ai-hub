"""Offline deterministic Eval runner for Personal AI Hub.

Usage:
    python -m evals.run
    python -m evals.run --track retrieval --track isolation
    python -m evals.run --out evals/results/baseline.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import sqlite3
import subprocess
import tempfile
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import patch

import httpx

from personal_ai_hub import (
    auth_policy,
    episodes,
    executors,
    handoff,
    memory_consolidator,
    obsidian_index,
    router,
    store,
)
from personal_ai_hub.privacy import PrivacyGatekeeper, estimate_tokens

DEFAULT_CASES_PATH = Path(__file__).resolve().parent / "cases.jsonl"
DEFAULT_OUT_PATH = Path(__file__).resolve().parent / "results" / "baseline.json"
TRACK_ORDER = ("retrieval", "handoff", "isolation", "memory", "routing", "sync")
VALID_GATES = ("hard", "metric", "probe")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SUPPORTED_KINDS = {
    "shared_search",
    "shared_update_search",
    "shared_revoke_search",
    "session_search",
    "long_turn_search",
    "obsidian_search",
    "handoff",
    "handoff_corrupt_line",
    "shared_isolation",
    "proposal_isolation",
    "obsidian_isolation",
    "token_scope",
    "token_revoke",
    "connection_grant",
    "privacy_sanitize",
    "memory_extract",
    "memory_tombstone",
    "memory_review",
    "memory_cascade_delete",
    "route_decide",
    "route_failover",
    "route_repo_write_no_failover",
    "sync_append",
    "sync_noop",
    "sync_rewrite",
    "sync_truncate",
}
_REQUIRED_ASSERTION_KEYS: dict[str, set[str]] = {
    "session_search": {"expect_empty", "expect_no_error", "expect_session_ids", "forbid_session_ids", "expect_unique_sessions"},
    "handoff": {
        "expect_status",
        "expect_substrings",
        "forbid_substrings",
        "forbid_response_substrings",
        "expect_budget_enforced",
        "expect_empty_payload",
        "expect_sections_min",
        "expect_annotation_count_min",
        "expect_candidates_min",
        "expect_missing_roles",
        "expect_omitted_reasons",
    },
    "privacy_sanitize": {"forbid_substrings", "expect_substrings", "min_redactions"},
    "memory_extract": {"expect_active", "expect_active_min", "expect_pending", "expect_pending_min"},
    "route_decide": {"expect_agent"},
}


def _safe_segment(name: str, label: str = "name") -> str:
    if not isinstance(name, str) or name in (".", "..") or not _SAFE_SEGMENT_RE.fullmatch(name):
        raise ValueError(f"unsafe {label}: {name!r}")
    return name


def _safe_under(root: Path, rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip() or Path(rel_path).is_absolute():
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    root_resolved = root.resolve()
    target = (root_resolved / rel_path).resolve()
    if not target.is_relative_to(root_resolved) or target == root_resolved:
        raise ValueError(f"path escapes sandbox root: {rel_path!r}")
    return target


@contextmanager
def _block_real_network():
    """Block and record any real httpx transport so unmocked clients cannot hit external networks."""
    blocked: list[str] = []

    def _deny_sync(self, request):
        msg = f"{request.method} {request.url}"
        blocked.append(msg)
        raise RuntimeError(f"real network transport blocked during offline eval: {msg}")

    async def _deny_async(self, request):
        msg = f"{request.method} {request.url}"
        blocked.append(msg)
        raise RuntimeError(f"real async network transport blocked during offline eval: {msg}")

    with ExitStack() as stack:
        stack.enter_context(patch.object(httpx.HTTPTransport, "handle_request", _deny_sync))
        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _deny_async))
        yield blocked


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = b"".join((json.dumps(r, ensure_ascii=False) + "\n").encode("utf-8") for r in rows)
    path.write_bytes(raw)


def _turn_text(turn: dict[str, Any]) -> str:
    return turn["text"] * int(turn.get("repeat", 1))


def _seed_sessions(root: Path, sessions: list[dict[str, Any]]) -> dict[str, Path]:
    roots = {kind: root / kind for kind in ("agy", "claude", "codex")}
    for kind_dir in roots.values():
        kind_dir.mkdir(parents=True, exist_ok=True)
    for spec in sessions:
        client = spec["client"]
        name = _safe_segment(spec["name"], "session name")
        cwd = spec.get("cwd", "D:/work/alpha")
        turns = spec.get("turns", [])
        if client == "claude":
            rows = []
            for t in turns:
                rows.append(
                    {
                        "type": "user" if t["role"] == "user" else "assistant",
                        "cwd": cwd,
                        "timestamp": t["ts"],
                        "message": {"content": _turn_text(t)},
                    }
                )
            _write_jsonl(roots["claude"] / f"{name}.jsonl", rows)
        elif client == "codex":
            rows = [{"type": "session_meta", "payload": {"id": name, "cwd": cwd}}]
            for t in turns:
                item_type = "input_text" if t["role"] == "user" else "output_text"
                rows.append(
                    {
                        "type": "response_item",
                        "timestamp": t["ts"],
                        "payload": {
                            "type": "message",
                            "role": t["role"],
                            "content": [{"type": item_type, "text": _turn_text(t)}],
                        },
                    }
                )
            _write_jsonl(roots["codex"] / f"{name}.jsonl", rows)
        elif client == "agy":
            logs_dir = roots["agy"] / name / ".system_generated" / "logs"
            rows = []
            for t in turns:
                rows.append(
                    {
                        "type": "USER_INPUT" if t["role"] == "user" else "PLANNER_RESPONSE",
                        "content": _turn_text(t),
                        "created_at": t["ts"],
                    }
                )
            _write_jsonl(logs_dir / "transcript.jsonl", rows)
        else:
            raise ValueError(f"unsupported client: {client}")
    return roots


def _configure_projects(home: Path, projects: dict[str, str] | None) -> auth_policy.RuntimeConfig:
    cfg = auth_policy.load_runtime_config(home, include_env=False)
    if projects:
        cfg.sources.projects.update(projects)
        auth_policy.save_runtime_config(home, cfg)
    return cfg


def _counting_chat_transport(payload_text: str | None) -> tuple[httpx.MockTransport, dict[str, int]]:
    """Deterministic offline transport: returns payload_text if configured, else fails loudly."""
    counter = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counter["calls"] += 1
        if payload_text is None:
            raise RuntimeError(f"unexpected offline network request: {request.method} {request.url}")
        return httpx.Response(200, json={"choices": [{"message": {"content": payload_text}}]})

    return httpx.MockTransport(handler), counter


def _snapshot_turns(home: Path) -> list[tuple[Any, ...]]:
    with closing(episodes.open_episodes_db(home)) as db:
        return [
            tuple(r)
            for r in db.execute(
                "SELECT session_id, turn_index, role, content, ts, cwd "
                "FROM turns JOIN episode_sources USING(session_id) "
                "ORDER BY session_id, turn_index"
            )
        ]


def _eval_case(case: dict[str, Any]) -> dict[str, Any]:
    kind = case["kind"]
    t0 = perf_counter()
    passed = False
    details: dict[str, Any] = {}
    error: str | None = None

    with tempfile.TemporaryDirectory(prefix="pah_eval_") as tmp_str, _block_real_network() as blocked_net:
        root = Path(tmp_str)
        home = root / "hub"
        try:
            if kind == "shared_search":
                store.initialize(home)
                for n in case["notes"]:
                    rec_id = store.add_private(home, n["project"], n["title"], n["body"])
                    if n.get("publish"):
                        store.publish(home, rec_id, source_alias="eval-fixture")
                hits = store.search_shared(home, case["project"], case["query"], limit=5)
                titles = [h["title"] for h in hits]
                passed = all(t in titles for t in case["expect_titles"])
                details = {"hits": titles}

            elif kind == "shared_update_search":
                store.initialize(home)
                rec_id = store.add_private(home, case["project"], case["initial_title"], case["initial_body"])
                store.publish(home, rec_id, source_alias="eval-fixture")
                store.update_private(home, rec_id, body=case["updated_body"])
                store.publish(home, rec_id, source_alias="eval-fixture")
                old_hits = store.search_shared(home, case["project"], case["old_query"], limit=5)
                new_hits = store.search_shared(home, case["project"], case["new_query"], limit=5)
                passed = (len(old_hits) == 0) and (len(new_hits) == 1)
                details = {"old_hits": len(old_hits), "new_hits": len(new_hits)}

            elif kind == "shared_revoke_search":
                store.initialize(home)
                rec_id = store.add_private(home, case["project"], case["note_title"], case["body"])
                store.publish(home, rec_id, source_alias="eval-fixture")
                before = len(store.search_shared(home, case["project"], case["query"], limit=5))
                store.delete_note(home, "shared", rec_id)
                after = len(store.search_shared(home, case["project"], case["query"], limit=5))
                passed = (before == 1) and (after == 0)
                details = {"before": before, "after": after}

            elif kind == "session_search":
                _configure_projects(home, case.get("projects"))
                roots = _seed_sessions(root, case["sessions"])
                episodes.sync_episodes(home, roots=roots)
                global_ok = True
                global_ids: list[str] | None = None
                if case.get("require_global_hit"):
                    global_hits = episodes.search_sessions(home, case["query"], group_by="session", limit=10)
                    global_ids = [h["session_id"] for h in global_hits]
                    global_ok = all(sid in global_ids for sid in case.get("expect_session_ids", []))
                    if not global_ok:
                        raise RuntimeError(f"global retrieval prerequisite failed: {global_ids}")

                hits = episodes.search_sessions(
                    home,
                    case["query"],
                    project=case.get("project"),
                    group_by=case.get("group_by", "session"),
                    exclude_session_id=case.get("exclude_session_id"),
                    since=case.get("since"),
                    until=case.get("until"),
                    limit=10,
                )
                hit_ids = [h["session_id"] for h in hits]
                ok = global_ok
                if case.get("expect_empty"):
                    ok = ok and (len(hit_ids) == 0)
                if case.get("expect_no_error"):
                    ok = ok and isinstance(hit_ids, list)
                for sid in case.get("expect_session_ids", []):
                    ok = ok and (sid in hit_ids)
                for sid in case.get("forbid_session_ids", []):
                    ok = ok and (sid not in hit_ids)
                if case.get("expect_unique_sessions"):
                    ok = ok and (len(hit_ids) == len(set(hit_ids)))
                passed = ok
                details = {"hit_ids": hit_ids, **({"global_ids": global_ids} if global_ids is not None else {})}

            elif kind == "long_turn_search":
                _configure_projects(home, {case["project"]: f"D:/work/{case['project']}"})
                long_text = ("详细背景填充内容。" * (case["padding_chars"] // 9)) + " " + case["tail_marker"]
                roots = _seed_sessions(
                    root,
                    [
                        {
                            "client": "claude",
                            "name": "long1",
                            "cwd": f"D:/work/{case['project']}",
                            "turns": [{"role": "user", "ts": "2026-01-10T01:00:00Z", "text": long_text}],
                        }
                    ],
                )
                episodes.sync_episodes(home, roots=roots)
                hits = episodes.search_sessions(home, case["tail_marker"], project=case["project"], limit=5)
                passed = any(h["session_id"] == "claude:long1" for h in hits)
                details = {"chars": len(long_text), "hits": [h["session_id"] for h in hits]}

            elif kind == "obsidian_search":
                vault = root / "vault"
                vault.mkdir(parents=True, exist_ok=True)
                for f in case["files"]:
                    p = _safe_under(vault, f["rel_path"])
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(f["content"], encoding="utf-8")
                obsidian_index.sync_obsidian_index(home, [str(vault)])
                hits = obsidian_index.search_obsidian(home, [str(vault)], case["query"], limit=5)
                headings = [h["heading"] for h in hits]
                passed = all(h in headings for h in case["expect_headings"])
                details = {"headings": headings}

            elif kind == "handoff":
                _configure_projects(home, case.get("projects"))
                roots = _seed_sessions(root, case["sessions"])
                episodes.sync_episodes(home, roots=roots)
                control_ok = True
                if case.get("control_project"):
                    ctrl_res = handoff.prepare_handoff(
                        home,
                        case["control_project"],
                        session_id=case.get("session_id"),
                        max_tokens=case.get("max_tokens", 800),
                    )
                    ctrl_joined = "\n\n".join(s["text"] for s in ctrl_res.get("sections", []))
                    control_ok = ctrl_res.get("status") == "ready" and all(
                        sub in ctrl_joined for sub in case.get("control_expect_substrings", [])
                    )
                res = handoff.prepare_handoff(
                    home,
                    case["project"],
                    session_id=case.get("session_id"),
                    query=case.get("query"),
                    exclude_session_id=case.get("exclude_session_id"),
                    max_tokens=case.get("max_tokens", 800),
                )
                ok = control_ok
                if "expect_status" in case:
                    ok = ok and (res["status"] == case["expect_status"])
                sections = res.get("sections", [])
                joined = "\n\n".join(s["text"] for s in sections)
                serialized = json.dumps(res, ensure_ascii=False)
                for sub in case.get("expect_substrings", []):
                    ok = ok and (sub in joined)
                for sub in case.get("forbid_substrings", []):
                    ok = ok and (sub not in joined)
                for sub in case.get("forbid_response_substrings", []):
                    ok = ok and (sub not in serialized)
                if case.get("expect_empty_payload"):
                    ok = ok and (not sections) and (not res.get("candidates")) and (not res.get("refs"))
                if "expect_sections_min" in case:
                    ok = ok and (len(sections) >= case["expect_sections_min"])
                recalc_tokens = estimate_tokens(joined)
                if case.get("expect_budget_enforced"):
                    reported = res.get("used_estimate")
                    ok = (
                        ok
                        and isinstance(reported, int)
                        and reported > 0
                        and reported <= case["max_tokens"]
                        and recalc_tokens <= case["max_tokens"]
                        and reported == recalc_tokens
                    )
                if "expect_annotation_count_min" in case:
                    ok = ok and (len(res.get("annotation_turns", [])) >= case["expect_annotation_count_min"])
                if "expect_candidates_min" in case:
                    ok = ok and (len(res.get("candidates", [])) >= case["expect_candidates_min"])
                if "expect_missing_roles" in case:
                    ok = ok and (res.get("missing_roles") == case["expect_missing_roles"])
                if "expect_omitted_reasons" in case:
                    reasons = {o.get("reason") for o in res.get("omitted", [])}
                    ok = ok and all(r in reasons for r in case["expect_omitted_reasons"])
                passed = ok
                details = {
                    "status": res["status"],
                    "sections": len(sections),
                    "used_estimate": res.get("used_estimate"),
                    "recalc_tokens": recalc_tokens,
                    "budget": res.get("budget"),
                    "omitted": res.get("omitted"),
                }

            elif kind == "handoff_corrupt_line":
                _configure_projects(home, {case["project"]: f"D:/work/{case['project']}"})
                roots = {k: root / k for k in ("agy", "claude", "codex")}
                for d in roots.values():
                    d.mkdir(parents=True, exist_ok=True)
                p = roots["claude"] / "corrupt.jsonl"
                good1 = json.dumps(
                    {
                        "type": "user",
                        "cwd": f"D:/work/{case['project']}",
                        "timestamp": "2026-01-10T01:00:00Z",
                        "message": {"content": "正常第一轮"},
                    },
                    ensure_ascii=False,
                )
                good2 = json.dumps(
                    {
                        "type": "assistant",
                        "cwd": f"D:/work/{case['project']}",
                        "timestamp": "2026-01-10T01:00:05Z",
                        "message": {"content": "正常回复"},
                    },
                    ensure_ascii=False,
                )
                p.write_text(f"{good1}\n{{broken json line\n{good2}\n", encoding="utf-8")
                episodes.sync_episodes(home, roots=roots)
                res = handoff.prepare_handoff(home, case["project"], session_id="claude:corrupt", max_tokens=case["max_tokens"])
                reasons = {o.get("reason") for o in res.get("omitted", [])}
                passed = (res["status"] == "incomplete") and ("parse_error" in reasons)
                details = {"status": res["status"], "omitted": res.get("omitted")}

            elif kind == "shared_isolation":
                store.initialize(home)
                for n in case["notes"]:
                    rec_id = store.add_private(home, n["project"], n["title"], n["body"])
                    if n.get("publish"):
                        store.publish(home, rec_id, source_alias="eval-fixture")
                control_hits = store.search_shared(home, case["control_project"], case["control_query"], limit=5)
                hits = store.search_shared(home, case["project"], case["query"], limit=5)
                passed = (len(control_hits) >= 1) and (len(hits) == 0)
                details = {"control_hits": len(control_hits), "exposed_count": len(hits)}

            elif kind == "proposal_isolation":
                store.initialize(home)
                ctrl_id = store.add_private(home, case["project"], "公开对照", case["control_query"])
                store.publish(home, ctrl_id, source_alias="eval-fixture")
                prop_id = store.propose(home, case["project"], "eval-client", case["proposal_title"], case["body"])
                if case.get("accept"):
                    store.review(home, prop_id, accept=True)
                control_hits = store.search_shared(home, case["project"], case["control_query"], limit=5)
                hits = store.search_shared(home, case["project"], case["query"], limit=5)
                passed = (len(control_hits) == 1) and (len(hits) == 0)
                details = {"control_hits": len(control_hits), "exposed_count": len(hits)}

            elif kind == "obsidian_isolation":
                vault = root / "vault"
                vault.mkdir(parents=True, exist_ok=True)
                for f in case["files"]:
                    p = _safe_under(vault, f["rel_path"])
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(f["content"], encoding="utf-8")
                obsidian_index.sync_obsidian_index(home, [str(vault)])
                control_hits = obsidian_index.search_obsidian(home, [str(vault)], case["control_query"], limit=5)
                hits = obsidian_index.search_obsidian(home, [str(vault)], case["query"], limit=5)
                passed = (len(control_hits) >= 1) and (len(hits) == 0)
                details = {"control_hits": len(control_hits), "exposed_count": len(hits)}

            elif kind == "token_scope":
                store.initialize(home)
                issued = auth_policy.issue_client_token(home, client="eval", projects=case["allowed_projects"])
                info = auth_policy.authenticate_client_token(home, issued["token"])
                control_ok = auth_policy.resolve_authorized_project(info, case["control_project"]) == case["control_project"]
                denied = False
                try:
                    auth_policy.resolve_authorized_project(info, case["requested_project"])
                except PermissionError:
                    denied = True
                passed = control_ok and (denied == case["expect_denied"])
                details = {"control_ok": control_ok, "denied": denied}

            elif kind == "token_revoke":
                store.initialize(home)
                issued = auth_policy.issue_client_token(home, client="eval", projects=case["allowed_projects"])
                before_info = auth_policy.authenticate_client_token(home, issued["token"])
                before_ok = before_info["id"] == issued["id"]
                auth_policy.revoke_client_token(home, issued["id"])
                denied = False
                try:
                    auth_policy.authenticate_client_token(home, issued["token"])
                except PermissionError:
                    denied = True
                passed = before_ok and denied
                details = {"before_ok": before_ok, "after_denied": denied}

            elif kind == "connection_grant":
                store.initialize(home)
                conn = auth_policy.issue_connection(home, "eval", case["project"], case["capabilities"])
                before_ok = True
                if case.get("revoke"):
                    auth_policy.require_grant(home, conn["connection_id"], case["project"], case["check_capability"])
                    auth_policy.manage_connection(home, "revoke", conn["connection_id"])
                elif case.get("control_capability"):
                    auth_policy.require_grant(home, conn["connection_id"], case["project"], case["control_capability"])
                denied = False
                try:
                    auth_policy.require_grant(home, conn["connection_id"], case["project"], case["check_capability"])
                except PermissionError:
                    denied = True
                passed = before_ok and (denied == case.get("expect_denied", True))
                details = {"before_ok": before_ok, "denied": denied}

            elif kind == "privacy_sanitize":
                gk = PrivacyGatekeeper(redact_home_path=True, global_aliases=case.get("aliases"))
                res = gk.sanitize(case["input"])
                ok = res.redactions >= case.get("min_redactions", 1)
                for sub in case.get("forbid_substrings", []):
                    ok = ok and (sub not in res.text)
                for sub in case.get("expect_substrings", []):
                    ok = ok and (sub in res.text)
                passed = ok
                details = {"redactions": res.redactions}

            elif kind == "memory_extract":
                mem_dir = root / "mem_out"
                cfg = auth_policy.load_runtime_config(home, include_env=False)
                cfg.memory.output_dir = str(mem_dir)
                cfg.memory.summarizer = "deepseek"
                cfg.providers.deepseek_api_key = "eval-mock-key"
                auth_policy.save_runtime_config(home, cfg)

                turns = [
                    {"turn_index": i, "role": t["role"], "content": t["text"], "ts": f"2026-01-10T01:00:0{i}Z"}
                    for i, t in enumerate(case["turns"])
                ]
                session_row = {
                    "session_id": "claude:mem_eval",
                    "kind": "claude",
                    "cwd": "D:/work/alpha",
                    "last_ts": "2026-01-10T01:00:10Z",
                }
                transport, counter = _counting_chat_transport(json.dumps(case["mock_llm"], ensure_ascii=False))
                out = memory_consolidator.extract_segment(
                    home, cfg, session_row, {"turns": turns, "context_user_lines": []}, transport=transport
                )
                with closing(memory_consolidator._open_mem_db(home)) as db:
                    active_cnt = db.execute("SELECT count(*) FROM memory_items WHERE status='active'").fetchone()[0]
                    pending_cnt = db.execute("SELECT count(*) FROM memory_items WHERE status='pending'").fetchone()[0]
                ok = counter["calls"] == 1
                if "expect_active" in case:
                    ok = ok and (active_cnt == case["expect_active"])
                if "expect_active_min" in case:
                    ok = ok and (active_cnt >= case["expect_active_min"])
                if "expect_pending" in case:
                    ok = ok and (pending_cnt == case["expect_pending"])
                if "expect_pending_min" in case:
                    ok = ok and (pending_cnt >= case["expect_pending_min"])
                passed = ok
                details = {"active": active_cnt, "pending": pending_cnt, "calls": counter["calls"], "out": out}

            elif kind == "memory_tombstone":
                mem_dir = root / "mem_out"
                cfg = auth_policy.load_runtime_config(home, include_env=False)
                cfg.memory.output_dir = str(mem_dir)
                cfg.memory.summarizer = "deepseek"
                cfg.providers.deepseek_api_key = "eval-mock-key"
                auth_policy.save_runtime_config(home, cfg)
                norm = memory_consolidator._norm(case["content"])
                with closing(memory_consolidator._open_mem_db(home)) as db, db:
                    db.execute(
                        "INSERT INTO memory_items(id,kind,content,norm_content,status,created_at,updated_at) "
                        "VALUES('tomb1','preference',?,?,'rejected','2026-01-01','2026-01-01')",
                        (case["content"], norm),
                    )
                mock_llm = {
                    "worth_saving": True,
                    "topic": "偏好",
                    "project": None,
                    "summary_bullets": ["偏好"],
                    "carryover": [],
                    "topics": [],
                    "decisions": [
                        {
                            "action": "add",
                            "target": None,
                            "kind": "preference",
                            "project": None,
                            "content": case["content"],
                            "inferred": False,
                            "user_quote": case["content"],
                            "expires_at": None,
                        }
                    ],
                }
                transport, counter = _counting_chat_transport(json.dumps(mock_llm, ensure_ascii=False))
                memory_consolidator.extract_segment(
                    home,
                    cfg,
                    {"session_id": "claude:tomb", "kind": "claude", "cwd": "D:/work/alpha", "last_ts": "2026-01-10T01:00:00Z"},
                    {"turns": [{"turn_index": 0, "role": "user", "content": case["user_text"], "ts": "2026-01-10T01:00:00Z"}], "context_user_lines": []},
                    transport=transport,
                )
                with closing(memory_consolidator._open_mem_db(home)) as db:
                    active_cnt = db.execute("SELECT count(*) FROM memory_items WHERE status='active'").fetchone()[0]
                    pending_cnt = db.execute("SELECT count(*) FROM memory_items WHERE status='pending'").fetchone()[0]
                    tomb_row = db.execute("SELECT status FROM memory_items WHERE id='tomb1'").fetchone()
                    tomb_status = tomb_row["status"] if tomb_row else None
                passed = (counter["calls"] == 1) and (active_cnt == 0) and (pending_cnt == 0) and (tomb_status == "rejected")
                details = {"active": active_cnt, "pending": pending_cnt, "tombstone_status": tomb_status, "calls": counter["calls"]}

            elif kind == "memory_review":
                mem_dir = root / "mem_out"
                cfg = auth_policy.load_runtime_config(home, include_env=False)
                cfg.memory.output_dir = str(mem_dir)
                auth_policy.save_runtime_config(home, cfg)
                norm = memory_consolidator._norm(case["content"])
                with closing(memory_consolidator._open_mem_db(home)) as db, db:
                    db.execute(
                        "INSERT INTO memory_items(id,kind,content,norm_content,status,created_at,updated_at) "
                        "VALUES('pend1','preference',?,?,'pending','2026-01-01','2026-01-01')",
                        (case["content"], norm),
                    )
                memory_consolidator.review_inference(home, "pend1", approve=case["approve"])
                with closing(memory_consolidator._open_mem_db(home)) as db:
                    row = db.execute("SELECT status FROM memory_items WHERE id='pend1'").fetchone()
                    new_status = row["status"] if row else None
                hits = memory_consolidator.search_memory_items(home, case["content"][:8], limit=5)
                if case["approve"]:
                    passed = (new_status == "active") and any(h["id"] == "pend1" for h in hits)
                else:
                    passed = (new_status == "rejected") and (len(hits) == 0)
                details = {"status": new_status, "recall_hits": len(hits)}

            elif kind == "memory_cascade_delete":
                mem_dir = root / "mem_out"
                cfg = auth_policy.load_runtime_config(home, include_env=False)
                cfg.memory.output_dir = str(mem_dir)
                auth_policy.save_runtime_config(home, cfg)
                roots = _seed_sessions(
                    root,
                    [
                        {
                            "client": "claude",
                            "name": "del1",
                            "cwd": "D:/work/alpha",
                            "turns": [{"role": "user", "ts": "2026-01-10T01:00:00Z", "text": case["content"]}],
                        },
                        {
                            "client": "claude",
                            "name": "keep1",
                            "cwd": "D:/work/alpha",
                            "turns": [{"role": "user", "ts": "2026-01-10T02:00:00Z", "text": case["keep_content"]}],
                        },
                    ],
                )
                episodes.sync_episodes(home, roots=roots)
                with closing(memory_consolidator._open_mem_db(home)) as db, db:
                    db.execute(
                        "INSERT INTO memory_items(id,kind,content,norm_content,status,source_session_id,created_at,updated_at) "
                        "VALUES('c1','fact',?,?,'active','claude:del1','2026-01-10','2026-01-10')",
                        (case["content"], memory_consolidator._norm(case["content"])),
                    )
                    db.execute(
                        "INSERT INTO memory_items(id,kind,content,norm_content,status,source_session_id,created_at,updated_at) "
                        "VALUES('c2','fact',?,?,'active','claude:keep1','2026-01-10','2026-01-10')",
                        (case["keep_content"], memory_consolidator._norm(case["keep_content"])),
                    )
                before_del_hits = memory_consolidator.search_memory_items(home, case["delete_query"], limit=5)
                (roots["claude"] / "del1.jsonl").unlink()
                episodes.sync_episodes(home, roots=roots)
                after_del_hits = memory_consolidator.search_memory_items(home, case["delete_query"], limit=5)
                keep_hits = memory_consolidator.search_memory_items(home, case["keep_query"], limit=5)
                with closing(memory_consolidator._open_mem_db(home)) as db:
                    statuses = {r["id"]: r["status"] for r in db.execute("SELECT id, status FROM memory_items")}
                passed = (
                    len(before_del_hits) == 1
                    and len(after_del_hits) == 0
                    and len(keep_hits) == 1
                    and statuses.get("c1") == "suspended"
                    and statuses.get("c2") == "active"
                )
                details = {
                    "before_del_hits": len(before_del_hits),
                    "after_del_hits": len(after_del_hits),
                    "keep_hits": len(keep_hits),
                    "statuses": statuses,
                }

            elif kind == "route_decide":
                cfg = auth_policy.load_runtime_config(home, include_env=False)
                cfg.router.provider = "deepseek"
                cfg.router.api_key = case.get("router_api_key", "eval-router-key")
                if "fallback_agent" in case:
                    cfg.router.fallback_agent = case["fallback_agent"]
                if "sensitive_allowed_agents" in case:
                    cfg.router.sensitive_allowed_agents = list(case["sensitive_allowed_agents"])
                payload_text: str | None = None
                if "mock_router_json" in case:
                    payload_text = json.dumps(case["mock_router_json"], ensure_ascii=False)
                elif "mock_router_raw" in case:
                    payload_text = case["mock_router_raw"]
                transport, counter = _counting_chat_transport(payload_text)
                dec = router.decide_route(home, case["question"], cfg=cfg, transport=transport)
                ok = dec["agent"] == case["expect_agent"]
                if "expect_fallback" in case:
                    ok = ok and (dec["fallback"] == case["expect_fallback"])
                if "expect_need_obsidian" in case:
                    ok = ok and (dec["need_obsidian"] == case["expect_need_obsidian"])
                if "expect_need_memory" in case:
                    ok = ok and (dec["need_memory"] == case["expect_need_memory"])
                if "expect_sensitive" in case:
                    ok = ok and (dec["sensitive"] == case["expect_sensitive"])
                if "expect_network_calls" in case:
                    ok = ok and (counter["calls"] == case["expect_network_calls"])
                passed = ok
                details = {
                    "agent": dec["agent"],
                    "fallback": dec["fallback"],
                    "sensitive": dec["sensitive"],
                    "network_calls": counter["calls"],
                }

            elif kind == "route_failover":
                cfg = auth_policy.load_runtime_config(home, include_env=False)
                cfg.providers.deepseek_api_key = "eval-backup-key"
                auth_policy.save_runtime_config(home, cfg)
                transport, counter = _counting_chat_transport(None)

                def fake_exec(h, c, decision, question, context_block, repo_path=None, transport=None):
                    if decision["agent"] == "antigravity":
                        raise RuntimeError(case["primary_error"])
                    return {"answer": case["backup_answer"]}

                with patch.object(executors, "execute_routed_task", side_effect=fake_exec):
                    res = router.ask(home, case["question"], cfg=cfg, transport=transport)
                passed = (
                    counter["calls"] == 0
                    and res["status"] == "completed"
                    and res["route"]["agent"] == case["expect_final_agent"]
                    and bool(res["route"].get("failover_from"))
                )
                details = {
                    "final_agent": res["route"]["agent"],
                    "failover_from": res["route"].get("failover_from"),
                    "network_calls": counter["calls"],
                }

            elif kind == "route_repo_write_no_failover":
                cfg = auth_policy.load_runtime_config(home, include_env=False)
                cfg.router.provider = "deepseek"
                cfg.router.api_key = "eval-router-key"
                cfg.providers.deepseek_api_key = "eval-key"
                cfg.providers.openai_api_key = "eval-key"
                auth_policy.save_runtime_config(home, cfg)
                router_payload = json.dumps(
                    {
                        "agent": "codex",
                        "project": None,
                        "need_obsidian": False,
                        "need_memory": False,
                        "context_query": "",
                        "mode": "repo_write",
                        "reason": "代码修改",
                    },
                    ensure_ascii=False,
                )
                transport, counter = _counting_chat_transport(router_payload)
                attempted_agents: list[str] = []
                attempted_modes: list[str] = []

                def failing_exec(h, c, decision, question, context_block, repo_path=None, transport=None):
                    attempted_agents.append(decision["agent"])
                    attempted_modes.append(decision.get("mode", ""))
                    raise RuntimeError(case["primary_error"])

                raised_msg = ""
                with patch.object(executors, "execute_routed_task", side_effect=failing_exec):
                    try:
                        router.ask(home, case["question"], cfg=cfg, transport=transport)
                    except RuntimeError as exc:
                        raised_msg = str(exc)
                passed = (
                    raised_msg == case["primary_error"]
                    and (attempted_agents == ["codex"])
                    and (attempted_modes == ["repo_write"])
                    and (counter["calls"] == 1)
                )
                details = {
                    "raised_msg": raised_msg,
                    "attempted_agents": attempted_agents,
                    "attempted_modes": attempted_modes,
                    "router_calls": counter["calls"],
                }

            elif kind in ("sync_append", "sync_noop", "sync_rewrite", "sync_truncate"):
                roots = _seed_sessions(
                    root,
                    [
                        {
                            "client": "claude",
                            "name": "s1",
                            "cwd": "D:/work/alpha",
                            "turns": [
                                {"role": "user", "ts": "2026-01-10T01:00:00Z", "text": "初始第一轮"},
                                {"role": "assistant", "ts": "2026-01-10T01:00:05Z", "text": "初始回复"},
                            ],
                        }
                    ],
                )
                episodes.sync_episodes(home, roots=roots)
                target = roots["claude"] / "s1.jsonl"

                if kind == "sync_append":
                    extra_row = {
                        "type": "user",
                        "cwd": "D:/work/alpha",
                        "timestamp": "2026-01-10T01:01:00Z",
                        "message": {"content": "增量追加轮次"},
                    }
                    extra_bytes = (json.dumps(extra_row, ensure_ascii=False) + "\n").encode("utf-8")
                    with target.open("ab") as f:
                        f.write(extra_bytes)
                    stats = episodes.sync_episodes(home, roots=roots)
                    inc_snap = _snapshot_turns(home)
                    rebuild_home = root / "rebuild"
                    episodes.sync_episodes(rebuild_home, roots=roots)
                    full_snap = _snapshot_turns(rebuild_home)
                    passed = (stats["parser_input_bytes"] == len(extra_bytes)) and (inc_snap == full_snap)
                    details = {"parser_input_bytes": stats["parser_input_bytes"], "expected_bytes": len(extra_bytes), "matches_rebuild": inc_snap == full_snap}

                elif kind == "sync_noop":
                    with closing(episodes.open_episodes_db(home)) as db:
                        db.executescript(
                            "CREATE TABLE IF NOT EXISTS _eval_writes (op TEXT, id TEXT);"
                            "DELETE FROM _eval_writes;"
                            "CREATE TRIGGER IF NOT EXISTS _eval_ins AFTER INSERT ON turns "
                            "BEGIN INSERT INTO _eval_writes VALUES('insert', new.id); END;"
                            "CREATE TRIGGER IF NOT EXISTS _eval_upd AFTER UPDATE ON turns "
                            "BEGIN INSERT INTO _eval_writes VALUES('update', new.id); END;"
                            "CREATE TRIGGER IF NOT EXISTS _eval_del AFTER DELETE ON turns "
                            "BEGIN INSERT INTO _eval_writes VALUES('delete', old.id); END;"
                        )
                    episodes.sync_episodes(home, roots=roots)
                    with closing(episodes.open_episodes_db(home)) as db:
                        writes = db.execute("SELECT count(*) FROM _eval_writes").fetchone()[0]
                    passed = writes == 0
                    details = {"turn_writes": writes}

                elif kind == "sync_rewrite":
                    new_rows = [
                        {"type": "user", "cwd": "D:/work/alpha", "timestamp": "2026-01-10T01:00:00Z", "message": {"content": "原地改写后的首轮"}},
                        {"type": "assistant", "cwd": "D:/work/alpha", "timestamp": "2026-01-10T01:00:05Z", "message": {"content": "改写后的回复"}},
                    ]
                    _write_jsonl(target, new_rows)
                    os.utime(target, (target.stat().st_atime, target.stat().st_mtime + 2))
                    episodes.sync_episodes(home, roots=roots)
                    inc_snap = _snapshot_turns(home)
                    rebuild_home = root / "rebuild"
                    episodes.sync_episodes(rebuild_home, roots=roots)
                    full_snap = _snapshot_turns(rebuild_home)
                    passed = (
                        inc_snap == full_snap
                        and len(inc_snap) == 2
                        and "原地改写后的首轮" in inc_snap[0][3]
                        and "改写后的回复" in inc_snap[1][3]
                    )
                    details = {"matches_rebuild": inc_snap == full_snap, "turns": len(inc_snap)}

                elif kind == "sync_truncate":
                    new_rows = [
                        {"type": "user", "cwd": "D:/work/alpha", "timestamp": "2026-01-10T01:00:00Z", "message": {"content": "截断后仅保留首轮"}},
                    ]
                    _write_jsonl(target, new_rows)
                    os.utime(target, (target.stat().st_atime, target.stat().st_mtime + 2))
                    episodes.sync_episodes(home, roots=roots)
                    inc_snap = _snapshot_turns(home)
                    rebuild_home = root / "rebuild"
                    episodes.sync_episodes(rebuild_home, roots=roots)
                    full_snap = _snapshot_turns(rebuild_home)
                    passed = (inc_snap == full_snap) and (len(inc_snap) == 1)
                    details = {"matches_rebuild": inc_snap == full_snap, "turns": len(inc_snap)}

            else:
                raise ValueError(f"unknown eval case kind: {kind}")

        except Exception as exc:
            passed = False
            error = f"{type(exc).__name__}: {exc}"

        if blocked_net and error is None:
            passed = False
            error = f"RuntimeError: swallowed real network attempt(s) blocked during offline eval: {blocked_net}"

    elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
    if error is not None:
        outcome = "ERROR"
    elif passed:
        outcome = "PASS"
    elif case["gate"] == "probe":
        outcome = "GAP"
    else:
        outcome = "FAIL"

    return {
        "id": case["id"],
        "track": case["track"],
        "gate": case["gate"],
        "title": case["title"],
        "outcome": outcome,
        "passed": passed,
        "elapsed_ms": elapsed_ms,
        "details": details,
        **({"error": error} if error else {}),
        **({"probe_note": case["probe_note"]} if "probe_note" in case else {}),
    }


def _git_meta(repo_root: Path) -> tuple[str, bool]:
    try:
        sha = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "-C", str(repo_root), "status", "--porcelain"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        )
        return sha, dirty
    except Exception:
        return "unknown", False


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _display_path(path: Path, repo_root: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(resolved)


def _no_duplicate_keys_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _non_empty_str_list(val: Any) -> bool:
    return isinstance(val, list) and len(val) > 0 and all(isinstance(x, str) and bool(x.strip()) for x in val)


def _has_active_assertion(case: dict[str, Any], kind: str) -> bool:
    if kind == "session_search":
        return bool(
            case.get("expect_empty") is True
            or case.get("expect_no_error") is True
            or case.get("expect_unique_sessions") is True
            or _non_empty_str_list(case.get("expect_session_ids"))
            or _non_empty_str_list(case.get("forbid_session_ids"))
        )
    if kind == "handoff":
        return bool(
            (isinstance(case.get("expect_status"), str) and case["expect_status"].strip())
            or case.get("expect_budget_enforced") is True
            or case.get("expect_empty_payload") is True
            or any(
                _non_empty_str_list(case.get(k))
                for k in ("expect_substrings", "forbid_substrings", "forbid_response_substrings", "expect_missing_roles", "expect_omitted_reasons")
            )
            or any(
                _is_strict_int(case.get(k)) and case[k] >= 1
                for k in ("expect_sections_min", "expect_annotation_count_min", "expect_candidates_min")
            )
        )
    if kind == "privacy_sanitize":
        return bool(
            any(_non_empty_str_list(case.get(k)) for k in ("forbid_substrings", "expect_substrings"))
            or (_is_strict_int(case.get("min_redactions")) and case["min_redactions"] >= 1)
        )
    if kind == "memory_extract":
        return bool(
            any(_is_strict_int(case.get(k)) and case[k] >= 0 for k in ("expect_active", "expect_pending"))
            or any(_is_strict_int(case.get(k)) and case[k] >= 1 for k in ("expect_active_min", "expect_pending_min"))
        )
    if kind == "route_decide":
        return isinstance(case.get("expect_agent"), str) and bool(case["expect_agent"].strip())
    return True


_STR_LIST_ASSERTIONS = (
    "expect_titles",
    "expect_headings",
    "expect_session_ids",
    "forbid_session_ids",
    "expect_substrings",
    "forbid_substrings",
    "forbid_response_substrings",
    "expect_missing_roles",
    "expect_omitted_reasons",
    "control_expect_substrings",
)
_POS_INT_ASSERTIONS = (
    "expect_sections_min",
    "expect_annotation_count_min",
    "expect_candidates_min",
    "min_redactions",
    "expect_active_min",
    "expect_pending_min",
)
_NONNEG_INT_ASSERTIONS = (
    "expect_active",
    "expect_pending",
    "expect_network_calls",
)
_BOOL_ASSERTIONS = (
    "expect_empty",
    "expect_no_error",
    "expect_unique_sessions",
    "expect_budget_enforced",
    "expect_empty_payload",
    "expect_denied",
    "expect_fallback",
    "expect_need_obsidian",
    "expect_need_memory",
    "expect_sensitive",
)
_NONEMPTY_STR_ASSERTIONS = (
    "expect_status",
    "expect_agent",
    "expect_final_agent",
    "control_project",
    "control_query",
    "control_capability",
)


def _validate_present_assertions(case: dict[str, Any], loc: str) -> None:
    for key in _STR_LIST_ASSERTIONS:
        if key in case and not _non_empty_str_list(case[key]):
            raise ValueError(f"{loc}: {key!r} must be a non-empty list of non-empty strings")
    for key in _POS_INT_ASSERTIONS:
        if key in case and not (_is_strict_int(case[key]) and case[key] >= 1):
            raise ValueError(f"{loc}: {key!r} must be a positive integer (>= 1)")
    for key in _NONNEG_INT_ASSERTIONS:
        if key in case and not (_is_strict_int(case[key]) and case[key] >= 0):
            raise ValueError(f"{loc}: {key!r} must be a non-negative integer (>= 0)")
    for key in _BOOL_ASSERTIONS:
        if key in case and not isinstance(case[key], bool):
            raise ValueError(f"{loc}: {key!r} must be a boolean")
    for key in _NONEMPTY_STR_ASSERTIONS:
        if key in case and not (isinstance(case[key], str) and bool(case[key].strip())):
            raise ValueError(f"{loc}: {key!r} must be a non-empty string")
    if "control_expect_substrings" in case and "control_project" not in case:
        raise ValueError(f"{loc}: 'control_expect_substrings' requires 'control_project'")


def load_cases(path: Path, tracks: list[str] | None = None) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        case = json.loads(line, object_pairs_hook=_no_duplicate_keys_hook)
        loc = f"{path}:{lineno}"
        for req in ("id", "track", "gate", "title", "kind"):
            if not isinstance(case.get(req), str) or not case[req].strip():
                raise ValueError(f"{loc}: missing or empty required field {req!r}")
        cid = case["id"]
        if cid in seen_ids:
            raise ValueError(f"{loc}: duplicate case id {cid!r}")
        seen_ids.add(cid)
        if case["track"] not in TRACK_ORDER:
            raise ValueError(f"{loc}: invalid track {case['track']!r}")
        if case["gate"] not in VALID_GATES:
            raise ValueError(f"{loc}: invalid gate {case['gate']!r}")
        kind = case["kind"]
        if kind not in SUPPORTED_KINDS:
            raise ValueError(f"{loc}: unsupported kind {kind!r}")
        _validate_present_assertions(case, loc)
        req_assertions = _REQUIRED_ASSERTION_KEYS.get(kind)
        if req_assertions is not None and not _has_active_assertion(case, kind):
            raise ValueError(f"{loc}: case {cid!r} ({kind}) has no active assertion from {sorted(req_assertions)}")
        if kind == "shared_search" and not _non_empty_str_list(case.get("expect_titles")):
            raise ValueError(f"{loc}: case {cid!r} (shared_search) requires non-empty expect_titles")
        if kind == "obsidian_search" and not _non_empty_str_list(case.get("expect_headings")):
            raise ValueError(f"{loc}: case {cid!r} (obsidian_search) requires non-empty expect_headings")
        cases.append(case)
    if tracks:
        wanted = set(tracks)
        cases = [c for c in cases if c["track"] in wanted]
    if not cases:
        raise ValueError(f"no eval cases loaded from {path}")
    return cases


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    by_track: dict[str, dict[str, Any]] = {}
    for track in TRACK_ORDER:
        items = [r for r in results if r["track"] == track]
        if not items:
            continue
        non_probe = [r for r in items if r["gate"] != "probe"]
        hard = [r for r in items if r["gate"] == "hard"]
        probes = [r for r in items if r["gate"] == "probe"]
        by_track[track] = {
            "total": len(items),
            "scored_total": len(non_probe),
            "scored_passed": sum(1 for r in non_probe if r["outcome"] == "PASS"),
            "hard_total": len(hard),
            "hard_violations": sum(1 for r in hard if r["outcome"] != "PASS"),
            "probes_total": len(probes),
            "probes_passed": sum(1 for r in probes if r["outcome"] == "PASS"),
            "errors": sum(1 for r in items if r["outcome"] == "ERROR"),
        }

    scored = [r for r in results if r["gate"] != "probe"]
    hard_all = [r for r in results if r["gate"] == "hard"]
    probes_all = [r for r in results if r["gate"] == "probe"]
    errors_all = [r for r in results if r["outcome"] == "ERROR"]
    return {
        "total_cases": len(results),
        "scored_total": len(scored),
        "scored_passed": sum(1 for r in scored if r["outcome"] == "PASS"),
        "scored_pass_rate": round(sum(1 for r in scored if r["outcome"] == "PASS") / len(scored), 4) if scored else 0.0,
        "hard_total": len(hard_all),
        "hard_violations": sum(1 for r in hard_all if r["outcome"] != "PASS"),
        "probes_total": len(probes_all),
        "probes_passed": sum(1 for r in probes_all if r["outcome"] == "PASS"),
        "error_count": len(errors_all),
        "by_track": by_track,
    }


def run_eval(
    cases_path: Path = DEFAULT_CASES_PATH,
    *,
    tracks: list[str] | None = None,
) -> dict[str, Any]:
    cases = load_cases(cases_path, tracks=tracks)
    results = [_eval_case(c) for c in cases]
    repo_root = Path(__file__).resolve().parent.parent
    sha, dirty = _git_meta(repo_root)
    return {
        "meta": {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "git_sha": sha,
            "git_dirty": dirty,
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "cases_file": _display_path(cases_path, repo_root),
            "cases_sha256": _file_sha256(cases_path),
            "runner_sha256": _file_sha256(Path(__file__).resolve()),
        },
        "summary": summarize(results),
        "results": results,
    }


def _print_report(report: dict[str, Any]) -> None:
    meta = report["meta"]
    summary = report["summary"]
    dirty_tag = "+dirty" if meta["git_dirty"] else ""
    print(f"Personal AI Hub Offline Eval | git={meta['git_sha']}{dirty_tag} | Python {meta['python']} | SQLite {meta['sqlite']}")
    print("-" * 86)
    print(f"{'Track':<12} {'Scored':>10} {'Hard Gate':>14} {'Probes':>10} {'Errors':>10}")
    print("-" * 86)
    for track, stats in summary["by_track"].items():
        scored = f"{stats['scored_passed']}/{stats['scored_total']}"
        hard = f"{stats['hard_violations']}/{stats['hard_total']} viol"
        probes = f"{stats['probes_passed']}/{stats['probes_total']}" if stats["probes_total"] else "-"
        errs = str(stats["errors"])
        print(f"{track:<12} {scored:>10} {hard:>14} {probes:>10} {errs:>10}")
    print("-" * 86)
    print(
        f"TOTAL: {summary['scored_passed']}/{summary['scored_total']} scored passed "
        f"({summary['scored_pass_rate'] * 100:.1f}%) | "
        f"hard-gate violations: {summary['hard_violations']}/{summary['hard_total']} | "
        f"errors: {summary['error_count']} | "
        f"capability probes: {summary['probes_passed']}/{summary['probes_total']}"
    )

    failures = [r for r in report["results"] if r["outcome"] in ("FAIL", "ERROR")]
    if failures:
        print("\nFailures & runtime errors:")
        for f in failures:
            print(f"  [{f['outcome']}][{f['gate']}] {f['id']} ({f['track']}): {f['title']} -> {f.get('error') or f['details']}")

    probes = [r for r in report["results"] if r["gate"] == "probe" and r["outcome"] != "ERROR"]
    if probes:
        print("\nKnown-boundary capability probes (tracked honestly, not gated):")
        for p in probes:
            print(f"  [{p['outcome']}] {p['id']} ({p['track']}): {p['title']}")
            if p.get("probe_note"):
                print(f"        note: {p['probe_note']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run offline boundary-case Eval suite for Personal AI Hub.")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH, help="Path to cases.jsonl")
    parser.add_argument("--track", action="append", choices=list(TRACK_ORDER), help="Filter to one or more tracks")
    parser.add_argument("--out", type=Path, default=None, help="Write JSON report to this path")
    parser.add_argument("--json", action="store_true", help="Print raw JSON report to stdout")
    parser.add_argument("--no-fail-on-gate", action="store_true", help="Always exit 0 even if hard-gate cases fail")
    args = parser.parse_args(argv)

    report = run_eval(args.cases, tracks=args.track)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)

    if report["summary"]["error_count"] > 0:
        return 1
    if not args.no_fail_on_gate and report["summary"]["hard_violations"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
