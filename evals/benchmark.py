"""Offline latency benchmark. Run with python -m evals.benchmark [--quick] [--out PATH]."""

import argparse
import hashlib
import json
import math
import os
import platform
import random
import shutil
import sqlite3
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from personal_ai_hub import auth_policy, episodes, executors, handoff, memory_consolidator, router, store, tasks
from personal_ai_hub.privacy import estimate_tokens

from .run import _block_real_network

SEED = 20261223
WARMUP = 4
PHRASE = "缓存失效策略"
DECISIONS = {
    10: "已确认决策：采用蓝绿发布。",
    32: "已确认决策：关闭预取。",
    54: "已确认决策：仅在校验版本号一致且签名验证成功后允许复用历史快照，否则重新加载。",
    76: "已确认决策：按租户隔离队列，每个租户独立计量请求和重试次数。"
        "超过配额后暂停低优先级任务，保留已经排队的写请求，等待下一个窗口恢复。",
    88: "已确认决策：保留回滚窗口。",
}


def environment(quick, samples):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=auth_policy.REPO_ROOT, text=True).strip()

    cpu = platform.processor() or platform.machine()
    if os.name == "nt":
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    return {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "git_sha": git("rev-parse", "HEAD"), "git_dirty": bool(git("status", "--porcelain")),
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "cpu": cpu, "logical_cpus": os.cpu_count(), "os": platform.platform(),
        "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "quick": quick, "seed": SEED, "warmup": WARMUP, "samples": samples,
        "percentiles": "nearest rank per request", "sync_runs": 1,
    }


def timed(fn):
    start = perf_counter()
    result = fn()
    return (perf_counter() - start) * 1000, result


def measure(fn, samples, workers=1):
    # Synchronize each wave before timing, excluding queue and thread startup.
    if workers == 1:
        rows = [timed(fn) for _ in range(WARMUP + samples)]
    else:
        barrier = Barrier(workers)

        def worker(_):
            barrier.wait()
            return timed(fn)

        rows = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in range((WARMUP + samples) // workers):
                rows.extend(pool.map(worker, range(workers)))
    times = sorted(ms for ms, _ in rows[WARMUP:])
    stats = {f"p{p}_ms": round(times[math.ceil(p * samples / 100) - 1], 3) for p in (50, 95, 99)}
    return stats, [out for _, out in rows]


def record(text, index=0, cwd=""):
    row = {"type": "assistant" if index % 2 else "user", "cwd": cwd,
           "timestamp": f"2026-01-01T00:{index // 60:02}:{index % 60:02}Z", "message": {"content": text}}
    return (json.dumps(row, ensure_ascii=False) + "\n").encode()


def sync(home, expected):
    ms, result = timed(lambda: episodes.sync_episodes(home, roots={"claude": home / "source"}))
    if result["total_turns"] != expected or result["total_parse_errors"] or result["warnings"]:
        raise RuntimeError(f"Unexpected index result: {result}")
    return ms, result


def measure_handoff(home, texts, samples):
    raw = estimate_tokens("\n\n".join(texts))
    rows = []
    for budget in (200, 800, 2000):
        stats, results = measure(lambda: handoff.prepare_handoff(
            home, "demo", session_id="claude:s0", max_tokens=budget), samples)
        first = results[0]
        payload = "\n\n".join(s["text"] for s in first["sections"])
        used = first["used_estimate"]
        if not 0 < used <= budget or used != estimate_tokens(payload) or any(r != first for r in results):
            raise RuntimeError("Inconsistent handoff or token accounting")
        kept = [i for i, text in DECISIONS.items() if text in payload]
        rows.append({"budget": budget, **stats, "used_estimate": used,
                     "compression_pct": round(100 * (1 - used / raw), 3),
                     "retained_turns": kept, "retention_pct": 100 * len(kept) / len(DECISIONS)})
    return {"session_turns": len(texts), "raw_session_tokens": raw,
            "token_rule": "CJK + ceil(other / 4)",
            "decision_turns": list(DECISIONS), "budgets": rows}


def measure_scale(home, turns, samples):
    source = home / "source"
    source.mkdir(parents=True)
    cfg = auth_policy.RuntimeConfig()
    cfg.sources.projects = {"demo": str(home)}
    auth_policy.save_runtime_config(home, cfg)
    rng = random.Random(SEED)
    per_file = min(1000, turns)
    for session in range(turns // per_file):
        texts = []
        for i in range(per_file):
            topic = PHRASE if i % 100 == 0 else rng.choice(("队列", "审计", "网关", "日志"))
            text = f"调试记录 {rng.randrange(1000000):06}，检查{topic}配置并确认服务状态。"
            texts.append(DECISIONS.get(i, text) if session == 0 else text)
        if session == 0:
            first_session = texts
        (source / f"s{session}.jsonl").write_bytes(b"".join(
            record(t, i, str(home) if i == 0 else "") for i, t in enumerate(texts)))
    ms, result = sync(home, turns)
    scale = {"turns": turns, "sessions": result["updated_sessions"],
             "episodes_mb": round((home / "episodes.sqlite3").stat().st_size / 1e6, 3),
             "index_ms": round(ms, 3), "turns_per_second": round(turns * 1000 / ms, 1),
             "search_sessions": {}}
    for workers in (1, 4):
        stats, hits = measure(lambda: episodes.search_sessions(home, PHRASE), samples, workers)
        if any(not batch or PHRASE not in batch[0]["excerpt"] for batch in hits):
            raise RuntimeError("Missing session search hit")
        scale["search_sessions"][str(workers)] = stats
    return scale, first_session


def measure_append(home, quick):
    path = home / "source" / "append.jsonl"
    path.parent.mkdir(parents=True)
    count = 32 if quick else 2560
    line = record("x" * (2048 - len(record(""))))
    path.write_bytes(line * count)
    sync(home, count)
    before = path.stat().st_size
    with path.open("ab") as stream:
        stream.write(record("y" * (2048 - len(record("")))))
    added = path.stat().st_size - before
    ms, result = sync(home, count + 1)
    parsed, checked = result["parser_input_bytes"], result["prefix_check_bytes"]
    if (parsed, checked) != (added, before):
        raise RuntimeError(f"Append did not resume at the old boundary: {result}")
    return {"before_bytes": before, "appended_bytes": added, "parser_input_bytes": parsed,
            "prefix_check_bytes": checked, "prefix_to_parser_ratio": checked / parsed, "sync_ms": round(ms, 3)}


def measure_shared(home, samples):
    store.initialize(home)
    with store.connect(home, "shared") as db:
        db.executemany("INSERT INTO notes VALUES(?,?,?,?,?,?)", (
            (f"{i:032x}", "demo", f"发布记录 {i}", (PHRASE if i % 20 == 0 else "灰度上线")
             + " API_KEY=synthetic_demo", "fixture", "2026-01-01") for i in range(1000)))
    rows = {}
    for query in ("缓存", PHRASE, "银河观测站"):
        stats, hits = measure(lambda: store.search_shared(home, "demo", query), samples)
        if any(bool(batch) != (query != "银河观测站") for batch in hits):
            raise RuntimeError(f"Unexpected shared search results for {query}")
        rows[query] = stats
    return {"notes": 1000, "queries": rows}


def measure_consolidation(home, cfg, samples):
    source = home / "source"
    source.mkdir()
    for i in range(WARMUP + samples):
        (source / f"m{i:03}.jsonl").write_bytes(record(f"缓存节点{i:03}使用只读副本。") + record("已记录。", 1))
    sync(home, 2 * (WARMUP + samples))

    def extract(prompt, **kwargs):
        quote = prompt.split("[USER]\n")[-1].splitlines()[0]
        return json.dumps({"worth_saving": True, "summary_bullets": [quote], "topics": [],
                           "decisions": [{"action": "add", "kind": "fact", "content": quote,
                                          "user_quote": quote, "inferred": False}]}, ensure_ascii=False)

    with patch.object(executors, "run_codex", side_effect=extract) as cli:
        stats, results = measure(lambda: memory_consolidator.consolidate_pending(
            home, cfg=cfg, limit=1, include_active=True, sleep_sec=0), samples)
    if cli.call_count != len(results) or any(
        r["stopped_reason"] or r["saved_sessions"] != 1 or r["active_memories_changed"] != 1 for r in results
    ):
        raise RuntimeError(f"Expected one saved fact per consolidation: {results[-1]}")
    return {**stats, "sessions_per_sample": 1, "turns_per_session": 2, "mock_calls": ["codex"]}


def measure_routes(home, cfg, samples):
    cfg.router.api_key = cfg.providers.deepseek_api_key = "offline"
    decision = json.dumps({"agent": "deepseek", "mode": "chat", "project": "demo",
                           "context_query": PHRASE, "need_memory": True, "need_obsidian": False,
                           "reason": "fixture"})
    calls = []
    prompts = []

    def api(url, key, model, messages, **kwargs):
        if kwargs.get("json_mode"):
            calls.append("route:deepseek")
            return decision
        calls.append("execute:deepseek")
        prompts.append(messages[-1]["content"])
        if name == "quota_failover":
            raise RuntimeError("429 quota exceeded")
        return "OK"

    def cli(prompt, **kwargs):
        calls.append("execute:codex")
        prompts.append(prompt)
        return "OK"

    rows = {}
    for name, question, expected in (
        ("explicit", "@deepseek " + PHRASE, ["execute:deepseek"]),
        ("notion", "Notion " + PHRASE, ["execute:codex"]),
        ("auto", PHRASE, ["route:deepseek", "execute:deepseek"]),
        ("quota_failover", PHRASE, ["route:deepseek", "execute:deepseek", "execute:codex"]),
    ):
        calls.clear()
        prompts.clear()
        with patch.object(executors, "call_openai_compatible", api), patch.object(executors, "run_codex", cli):
            stats, results = measure(lambda: router.ask(home, question, project="demo", cfg=cfg), samples)
        ctx = results[0]["context"]
        if (calls != expected * len(results) or any("API_KEY=[REDACTED_SECRET]" not in p for p in prompts)
                or any(not r.get("episode_session_id") or r["context"] != ctx for r in results)
                or not 0 < ctx["used_estimate"] <= ctx["budget"] <= 800):
            raise RuntimeError(f"Invalid route, context or redaction: {name}")
        rows[name] = {**stats, "mock_calls": expected, "context_budget": ctx["budget"],
                      "used_estimate": ctx["used_estimate"], "shared_hits": ctx["shared_hits"]}
    return rows


@contextmanager
def workspace():
    # In restricted Windows tokens, TemporaryDirectory's mode 0700 can deny
    # access to the creating process. Inherit the system temp directory ACL.
    temp = auth_policy.ensure_outside_repo(Path(tempfile.gettempdir()))
    root = temp / f"pah_bench_{uuid4().hex}"
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield root
    finally:
        shutil.rmtree(root)


def run_benchmark(quick=False):
    start = perf_counter()
    samples = 4 if quick else 100
    meta = environment(quick, samples)
    scales = []
    with (workspace() as root, _block_real_network() as blocked,
          patch.object(subprocess, "Popen", side_effect=RuntimeError("Offline benchmark")) as process):
        for turns in ((100,) if quick else (1000, 10000, 50000)):
            home = root / str(turns)
            scale, texts = measure_scale(home, turns, samples)
            scales.append(scale)
            if len(scales) == 1:
                handoffs = measure_handoff(home, texts, samples)
        append = measure_append(root / "append", quick)
        home = root / "dispatch"
        (home / "logs").mkdir(parents=True)
        shared = measure_shared(home, samples)
        cfg = auth_policy.RuntimeConfig()
        cfg.memory.output_dir = str(home / "memory")
        consolidation = measure_consolidation(home, cfg, samples)
        routes = measure_routes(home, cfg, samples)
        if blocked or process.called:
            raise RuntimeError("Unexpected outbound HTTP or subprocess attempt")
    meta["elapsed_s"] = round(perf_counter() - start, 3)
    return {
        "meta": meta,
        "table_a": {
            "model_calls": 0, "api_usd": 0, "session_query": PHRASE, "scales": scales,
            "search_shared": shared, "prepare_handoff": handoffs, "append": append,
        },
        "table_b": {
            "routes": routes, "memory_consolidate": consolidation,
            "default_wait_seconds": tasks.DEFAULT_WAIT_SECONDS, "local_only": True,
            "external_latency_ms": None, "billing_usage": None, "actual_api_usd": 0,
            "api_formula_usd": "sum((cache_hit * P_hit + cache_miss * P_miss + output * P_out) / 1000000)",
            "subscription_cli": "N/A",
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    report = run_benchmark(args.quick)
    data = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(data + "\n", encoding="utf-8")
        print(f"{args.out} ({report['meta']['elapsed_s']} s)")
    else:
        print(data)


if __name__ == "__main__":
    main()
