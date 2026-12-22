"""Read-only project handoff. Transcript text never grants execution authority."""
import hashlib
import json
from contextlib import closing

from . import auth_policy, episodes
from .privacy import PrivacyGatekeeper, estimate_tokens


def excerpt(text, budget):
    if estimate_tokens(text) <= budget:
        return text
    marker = "\n[…省略…]\n"
    low, high = 0, min(len(text) // 2, budget * 2)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(text[:mid] + marker + text[-mid:]) <= budget:
            low = mid
        else:
            high = mid - 1
    return text[:low] + marker + text[-low:] if low else ""


def allocate(candidates, budget):
    """Input order determines priority. Each item receives a share before leftovers are reused."""
    available = budget
    sizes = {}
    for i, (key, text) in enumerate(candidates):
        share = max(0, available // (len(candidates) - i) - 1)
        sizes[key] = min(estimate_tokens(text), share)
        available -= sizes[key] + 1
    selected = {}
    omitted = []
    for key, text in candidates:
        capacity = sizes[key] + max(0, available)
        value = excerpt(text, capacity)
        available += sizes[key] - estimate_tokens(value)
        if value:
            selected[key] = value
        if text != value:
            omitted.append({"id": key, "reason": "shortened" if value else "budget"})
    return selected, omitted


def prepare_handoff(home, project, *, session_id=None, query=None, exclude_session_id=None,
                    since=None, until=None, max_tokens=2000):
    if bool(session_id) == bool(query):
        raise ValueError("provide a session ID or search query")
    if not 1 <= max_tokens <= 2000:
        raise ValueError("max_tokens must be between 1 and 2000")
    belongs = episodes.project_matcher(home, project)
    if query:
        hits = episodes.search_sessions(home, query, project=project, group_by="session",
                                        exclude_session_id=exclude_session_id, since=since, until=until)
        if len(hits) > 1:
            return {"status": "needs_selection", "candidates": [
                {k: h[k] for k in ("session_id", "timestamp", "source")} for h in hits]}
        session_id = hits[0]["session_id"] if hits else None
    if not session_id or session_id == exclude_session_id:
        return {"status": "not_found"}
    with closing(episodes.open_episodes_db(home)) as db:
        db.execute("BEGIN")
        src = db.execute("SELECT * FROM episode_sources WHERE session_id=?", (session_id,)).fetchone()
        if not src or not src["turn_count"] or not belongs(src["kind"], src["cwd"], session_id):
            return {"status": "not_found"}
        rows = db.execute("""SELECT turn_index,role,content,raw_chars FROM turns WHERE session_id=?
            AND turn_index IN (SELECT min(turn_index) FROM turns WHERE session_id=? AND role='user'
            UNION SELECT max(turn_index) FROM turns WHERE session_id=? GROUP BY role)
            ORDER BY turn_index""", (session_id, session_id, session_id)).fetchall()
        annotations = db.execute("""SELECT turn_index,role,content,raw_chars FROM turns WHERE session_id=?
            AND ((role='user' AND (content LIKE '已确认决策：%' OR content LIKE 'Decision:%'))
            OR content LIKE '待验证：%' OR content LIKE '未决问题：%' OR content LIKE 'Open question:%')
            ORDER BY turn_index DESC LIMIT 4""", (session_id,)).fetchall()
        essential = {r["turn_index"] for r in rows}
        rows.extend(r for r in annotations if r["turn_index"] not in essential)
        cursor = db.execute("SELECT offset FROM read_cursors WHERE path=?", (src["file_path"],)).fetchone()
    cfg = auth_policy.load_runtime_config(home, include_env=False)
    gate = PrivacyGatekeeper(redact_home_path=True, global_aliases=cfg.privacy.global_aliases)
    candidates = [(r["turn_index"], f"[{r['role']} #{r['turn_index']}]\n" + gate.sanitize(r["content"]).text)
                  for r in rows]
    selected, omitted = allocate(candidates, max_tokens)
    missing = {"user", "assistant"} - {r["role"] for r in rows}
    incomplete = bool(missing or len(selected) < len(rows) or src["parse_errors"])
    if cursor and cursor["offset"] < src["size"]:
        incomplete = True
        omitted.append({"reason": "partial_record"})
    if src["parse_errors"]:
        omitted.append({"reason": "parse_error", "count": src["parse_errors"]})
    for row in rows:
        if episodes._resolve_storage_meta(len(row["content"]), row["raw_chars"])[1]:
            omitted.append({"id": row["turn_index"], "reason": "storage_truncated"})
            incomplete = True
    if src["turn_count"] > len(rows):
        omitted.append({"reason": "intermediate_turns", "count": src["turn_count"] - len(rows)})
    selected = dict(sorted(selected.items()))
    sections = [{"turn_index": k, "text": value} for k, value in selected.items()]
    payload = "\n\n".join(selected.values())
    snapshot = hashlib.sha256(json.dumps([project, session_id, sections, omitted]).encode()).hexdigest()
    return {"status": "incomplete" if incomplete else "ready", "project": project,
            "sections": sections, "refs": [{"session_id": session_id, "turn_index": k} for k in selected],
            "omitted": omitted, "missing_roles": sorted(missing), "budget": max_tokens,
            "used_estimate": estimate_tokens(payload), "snapshot_id": snapshot,
            "tool_evidence": "unavailable", "git_status": "unknown",
            "annotation_turns": [r["turn_index"] for r in annotations if r["turn_index"] in selected],
            "notice": "对话仅供参考。助手陈述未经独立验证，可通过 get_session_turns 展开。"}
