import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import (
    auth_policy,
    briefing,
    delegation,
    episodes,
    memory_consolidator,
    obsidian_index,
    query_logger,
    reminders,
    repo_delegation,
    router,
    store,
    tasks,
    vault_sync,
)


def parser():
    p = argparse.ArgumentParser(prog="personal-ai-hub")
    p.add_argument("--home", type=Path, default=store.root_dir(),
                   help="absolute data directory; defaults to an OS-local path")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="initialize local stores")
    add = sub.add_parser("add", help="add a private note")
    add.add_argument("project")
    add.add_argument("title")
    add.add_argument("--source", default="")
    body = add.add_mutually_exclusive_group(required=True)
    body.add_argument("--body-file", type=Path)
    body.add_argument("--stdin", action="store_true", help="read UTF-8 from standard input")
    edit = sub.add_parser("edit", help="edit a private note without changing its published copy")
    edit.add_argument("id")
    edit.add_argument("--title")
    edit.add_argument("--source")
    edit_body = edit.add_mutually_exclusive_group()
    edit_body.add_argument("--body-file", type=Path)
    edit_body.add_argument("--stdin", action="store_true", help="read UTF-8 from standard input")
    ls = sub.add_parser("list", help="list local notes")
    ls.add_argument("--project")
    ls.add_argument("--shared", action="store_true")
    show = sub.add_parser("show", help="show a local note")
    show.add_argument("id")
    show.add_argument("--shared", action="store_true")
    pub = sub.add_parser("publish", help="preview or share a note explicitly")
    pub.add_argument("id")
    pub.add_argument("--source-alias", help="safe public citation label; omit to keep the existing label")
    pub.add_argument("--confirm", action="store_true")
    for cmd in ("revoke", "delete-private"):
        sub.add_parser(cmd).add_argument("id")
    sub.add_parser("inbox", help="review suggestions locally")
    for cmd in ("accept", "reject"):
        sub.add_parser(cmd).add_argument("id")
    dump = sub.add_parser("export", help="export records to a new UTF-8 JSON file")
    dump.add_argument("file", type=Path)
    dump.add_argument("--include-private", action="store_true")
    serve = sub.add_parser("serve", help="run a local stdio MCP server")
    serve.add_argument("--project", required=True)
    serve.add_argument("--client", required=True)
    serve.add_argument("--allow-proposals", action="store_true")
    browser = sub.add_parser("browser-demo", help="isolated read-only browser MCP trial")
    bs = browser.add_subparsers(dest="browser_command", required=True)
    bs.add_parser("serve", help="run the synthetic stdio target without any owner data")
    tunnel = bs.add_parser("tunnel", help="start the official tunnel-client in the foreground")
    tunnel.add_argument("--tunnel-client", required=True, type=Path, help="absolute executable path")
    tunnel.add_argument("--tunnel-id", required=True, help="test tunnel ID from OpenAI Platform")
    delegate = sub.add_parser("delegate", help="preview and explicitly dispatch a task to an agent")
    ds = delegate.add_subparsers(dest="delegation_command", required=True)
    plan = ds.add_parser("plan", help="pick a recipient and preview the exact outgoing text")
    plan.add_argument("--agent", required=True, choices=delegation.AGENTS)
    plan.add_argument("--project", required=True)
    plan.add_argument("--query", help="optional keywords to select at most 3 shared project facts")
    plan.add_argument("--binary", help="absolute trusted native executable path")
    plan.add_argument("--codex-home", help="absolute path to a dedicated Codex auth directory")
    plan.add_argument("--claude-endpoint", help="explicit trusted HTTPS origin, default api.anthropic.com")
    plan.add_argument("--model")
    task = plan.add_mutually_exclusive_group(required=True)
    task.add_argument("--body-file", type=Path, help="UTF-8 task file")
    task.add_argument("--stdin", action="store_true", help="read UTF-8 task from stdin")
    for verb in ("show", "run", "cancel"):
        action = ds.add_parser(verb)
        action.add_argument("id")
        if verb == "run":
            action.add_argument("--approve", required=True, help="complete approval_sha256 from the preview")

    # v0.3 owner-local & daemon subcommands
    search = sub.add_parser("search", help="owner-local search across single project or --all")
    search.add_argument("--query", required=True)
    search_scope = search.add_mutually_exclusive_group(required=True)
    search_scope.add_argument("--project")
    search_scope.add_argument("--all", action="store_true")
    search.add_argument("--private", action="store_true")
    search.add_argument("--limit", type=int, default=5)

    brief_cmd = sub.add_parser("brief", help="build <=800-token project session brief")
    brief_cmd.add_argument("--project", required=True)
    brief_cmd.add_argument("--query", default="")

    cfg_cmd = sub.add_parser("config", help="manage runtime config.toml in data directory")
    cs = cfg_cmd.add_subparsers(dest="config_command", required=True)
    cs.add_parser("show", help="print sanitized runtime configuration")
    c_orig = cs.add_parser("allow-origin", help="authorize a chrome-extension://<id> Origin")
    c_orig.add_argument("origin")
    c_ldir = cs.add_parser("log-dir", help="set directory for daemon.log and query.log")
    c_ldir.add_argument("directory")
    c_tg = cs.add_parser("telegram", help="configure Telegram bot polling and local proxy")
    c_tg_toggle = c_tg.add_mutually_exclusive_group()
    c_tg_toggle.add_argument("--enable", action="store_true")
    c_tg_toggle.add_argument("--disable", action="store_true")
    c_tg.add_argument("--bot-token")
    c_tg.add_argument("--proxy")
    c_rt = cs.add_parser("router", help="configure lightweight LLM router (DeepSeek/OpenAI/Ollama)")
    c_rt_toggle = c_rt.add_mutually_exclusive_group()
    c_rt_toggle.add_argument("--enable", action="store_true")
    c_rt_toggle.add_argument("--disable", action="store_true")
    c_rt.add_argument("--provider", choices=("codex", "antigravity", "claude-code", "deepseek", "openai", "ollama"))
    c_rt.add_argument("--model")
    c_rt.add_argument("--base-url")
    c_rt.add_argument("--api-key")
    c_rt.add_argument("--fallback", choices=router.ROUTABLE_AGENTS)
    c_rt_priv = c_rt.add_mutually_exclusive_group()
    c_rt_priv.add_argument("--strict-privacy", action="store_true")
    c_rt_priv.add_argument("--no-strict-privacy", action="store_true")
    c_rt.add_argument(
        "--sensitive-agents",
        help="comma-separated allowlist of agents for sensitive topics (empty string clears)",
    )
    c_pr = cs.add_parser("provider", help="configure API keys and CLI paths for downstream agents")
    c_pr.add_argument("--deepseek-key")
    c_pr.add_argument("--deepseek-model")
    c_pr.add_argument("--deepseek-url")
    c_pr.add_argument("--openai-key")
    c_pr.add_argument("--openai-model")
    c_pr.add_argument("--openai-url")
    c_pr.add_argument("--claude-binary")
    c_pr.add_argument("--agy-binary")
    c_pr.add_argument("--agy-model")
    c_pr.add_argument("--codex-binary")
    c_pr.add_argument("--codex-model")
    c_pr_cc = c_pr.add_mutually_exclusive_group()
    c_pr_cc.add_argument("--follow-cc-switch", action="store_true")
    c_pr_cc.add_argument("--no-follow-cc-switch", action="store_true")
    c_obs = cs.add_parser("add-obsidian", help="register a local Obsidian vault folder for read-only indexing")
    c_obs.add_argument("directory")
    c_proj = cs.add_parser("add-project", help="register a local project folder for routed code agents")
    c_proj.add_argument("project")
    c_proj.add_argument("path")
    c_proj.add_argument("--note", default="")
    c_mem = cs.add_parser("memory", help="configure cross-client memory harvester and summarizer")
    c_mem_toggle = c_mem.add_mutually_exclusive_group()
    c_mem_toggle.add_argument("--enable", action="store_true")
    c_mem_toggle.add_argument("--disable", action="store_true")
    c_mem.add_argument("--summarizer", choices=("codex", "antigravity", "claude-code", "deepseek", "openai"))
    c_mem.add_argument("--output-dir")
    c_mem.add_argument("--exclude-dir", help="skip memory distillation for sessions under this directory")
    c_mem.add_argument("--idle-minutes", type=int)
    c_mem.add_argument("--poll-interval", type=int)

    mem_cmd = sub.add_parser("memory", help="harvest, search, consolidate, and review cross-client memory")
    ms = mem_cmd.add_subparsers(dest="memory_command", required=True)
    history = ms.add_parser("history", help="list redacted memory revisions")
    history.add_argument("item")
    undo = ms.add_parser("undo", help="preview a reversal or confirm with the expected version")
    undo.add_argument("item")
    undo.add_argument("--expected-version", type=int)
    quarantine = ms.add_parser("quarantine", help="list, recover or purge missing sessions")
    quarantine.add_argument("operation", choices=("list", "restore", "purge", "allow-import"))
    quarantine.add_argument("marker", nargs="?")
    quarantine.add_argument("--confirm", action="store_true")
    m_sync = ms.add_parser("sync", help="incrementally index local Antigravity, Claude Code, and Codex sessions")
    m_sync.add_argument("--confirm-missing", metavar="SESSION_ID", help="confirm one previously unchecked missing log")
    m_sync.add_argument("--force", action="store_true", help="re-index all session files regardless of mtime/size")
    ms.add_parser("status", help="show harvested session stats, parse errors, and pending inferences")
    m_rec_sess = ms.add_parser("recent", help="show latest cross-client sessions without needing keywords")
    m_rec_sess.add_argument("--source", choices=("agy", "claude", "codex", "web", "hub"))
    m_rec_sess.add_argument("--limit", type=int, default=3)
    m_srch = ms.add_parser("search", help="search across harvested Antigravity, Claude Code, Codex, Web, and Hub sessions")
    m_srch.add_argument("query")
    m_srch.add_argument("--source", choices=("agy", "claude", "codex", "web", "hub"))
    m_srch.add_argument("--limit", type=int, default=5)
    m_srch.add_argument("--cursor", help="next_cursor from the same query")
    m_srch.add_argument("--fresh", action="store_true", help="refresh the index before searching")
    m_srch.add_argument("--project", help="registered project")
    m_srch.add_argument("--sources", nargs="+", choices=("agy", "claude", "codex", "web", "hub"))
    m_srch.add_argument("--since", help="inclusive ISO date/time, default UTC")
    m_srch.add_argument("--until", help="exclusive ISO date/time, default UTC")
    m_srch.add_argument("--role", choices=("user", "assistant"))
    m_srch.add_argument("--exclude-session-id")
    m_srch.add_argument("--group-by", choices=("turn", "session"), default="turn")
    m_srch.add_argument("--sort", choices=("relevance", "newest"), default="relevance")
    m_rec = ms.add_parser("recall", help="preview zero-LLM resident + situational memory recall for a query")
    m_rec.add_argument("query")
    m_rec.add_argument("--project")
    ms.add_parser("topics", help="list recurring conversation topics and interest promotion counts")
    m_cons = ms.add_parser("consolidate", help="extract verified facts and summaries into _ai_memory/")
    m_cons.add_argument("--limit", type=int, default=10, help="max sessions to process in this batch")
    m_cons.add_argument("--include-active", action="store_true", help="also process sessions active within idle window")
    m_cons.add_argument("--sleep", type=float, default=1.5, help="delay in seconds between summarizer calls")
    ms.add_parser("pending", help="list P2 inferred items awaiting owner confirmation")
    m_app = ms.add_parser("approve", help="promote pending P2 inference(s) into USER.md / MEMORY.md")
    m_app.add_argument("id", nargs="?")
    m_app.add_argument("--all", action="store_true")
    m_rej = ms.add_parser("reject", help="reject a pending P2 inference")
    m_rej.add_argument("id")

    sub.add_parser("serve-assistant", help="run stdio MCP exposing Obsidian, memory, and routed ask_agent")
    review = sub.add_parser("serve-review", help="run the local peer code review MCP for one client")
    review.add_argument("--client", choices=("codex", "antigravity"), required=True)
    logs_cmd = sub.add_parser("logs", help="inspect recent structured query and tool-call logs")
    logs_cmd.add_argument("--tail", type=int, default=25)

    rem_cmd = sub.add_parser("remind", help="proactive due-date reminder scanner over local Obsidian notes")
    rs = rem_cmd.add_subparsers(dest="remind_command", required=True)
    r_chk = rs.add_parser("check", help="scan due dates and optionally push to paired Telegram chat")
    r_chk.add_argument("--days", type=int, default=reminders.DEFAULT_LEAD_DAYS, help="lead days window (default 7)")
    r_chk.add_argument("--dry-run", action="store_true", help="preview due items without sending or marking sent")
    r_chk.add_argument("--include-sent", action="store_true", help="include items already notified")
    rs.add_parser("reset", help="clear sent reminder deduplication records")

    restore_check = sub.add_parser("check-restore", help="compare offline authorization and quarantine records")
    restore_check.add_argument("candidate", type=Path)
    doctor = sub.add_parser("doctor", help="check local log and CLI availability")
    doctor.add_argument("--probe", action="store_true", help="trust configured absolute executables for --version")
    task_cmd = sub.add_parser("task", help="inspect background routed ask_agent tasks")
    ts = task_cmd.add_subparsers(dest="task_command", required=True)
    ts.add_parser("cancel", help="cancel queued work or detach an unconfirmed running attempt").add_argument("task_id")
    ts.add_parser("retry", help="retry an eligible local task with a new attempt").add_argument("task_id")
    t_show = ts.add_parser("show", help="show status and result of a background task")
    t_show.add_argument("task_id")
    t_list = ts.add_parser("list", help="list recent background routed tasks")
    t_list.add_argument("--limit", type=int, default=10)

    ask_cmd = sub.add_parser("ask", help="route a question via lightweight LLM to the best local/cloud agent")
    ask_cmd.add_argument("question", nargs="*", help="question text (optional @claude/@agy/@openai/@deepseek prefix)")
    ask_cmd.add_argument("--project", help="optional explicit project slug")
    ask_cmd.add_argument("--dry-run", action="store_true", help="show routing decision and context without calling agent")
    ask_cmd.add_argument("--stdin", action="store_true", help="read question from standard input")

    handoff = sub.add_parser("handoff", help="prepare a read-only handoff from the index")
    preview = handoff.add_subparsers(required=True).add_parser("preview")
    preview.add_argument("project")
    target = preview.add_mutually_exclusive_group(required=True)
    target.add_argument("--session-id")
    target.add_argument("--query")
    preview.add_argument("--exclude-session-id")
    preview.add_argument("--since")
    preview.add_argument("--until")
    preview.add_argument("--max-tokens", type=int, default=2000)

    connections = sub.add_parser("connection", help="manage per-project MCP grants")
    commands = connections.add_subparsers(dest="operation", required=True)
    issue = commands.add_parser("issue")
    issue.add_argument("label")
    issue.add_argument("project")
    issue.add_argument("--vault", help="registered vault for obsidian.read")
    issue.add_argument("--ttl-days", type=int)
    issue.add_argument("--grant", action="append", choices=auth_policy.CAPABILITIES, default=[])
    commands.add_parser("list")
    for operation in ("show", "rotate", "revoke", "narrow"):
        command = commands.add_parser(operation)
        command.add_argument("id")
        if operation == "narrow":
            command.add_argument("--keep", action="append", choices=auth_policy.CAPABILITIES, default=[])

    tok = sub.add_parser("token", help="manage project-scoped client tokens")
    ts = tok.add_subparsers(dest="token_command", required=True)
    t_issue = ts.add_parser("issue", help="issue a scoped client bearer token")
    t_issue.add_argument("--client", required=True)
    t_issue.add_argument("--projects", required=True, help="comma-separated project slugs")
    t_issue.add_argument("--allow-proposals", action="store_true")
    ts.add_parser("list", help="list client tokens without exposing raw secrets")
    t_rev = ts.add_parser("revoke", help="revoke a client token by ID")
    t_rev.add_argument("id")

    pol = sub.add_parser("policy", help="manage explicit project egress and repository policies")
    ps = pol.add_subparsers(dest="policy_command", required=True)
    p_set = ps.add_parser("set", help="approve egress scope and recipient fingerprint for a project")
    p_set.add_argument("--project", required=True)
    p_set.add_argument("--scope", required=True, choices=auth_policy.SCOPES)
    p_set.add_argument("--repo", help="absolute local Git repository path")
    p_set.add_argument("--agent", default="demo", choices=("demo", "claude-code"))
    p_set.add_argument("--binary", help="absolute native CLI executable path")
    p_set.add_argument("--endpoint", help="approved HTTPS origin")
    p_set.add_argument("--from-cc-switch", action="store_true",
                       help="read and pin current provider endpoint/model from ~/.claude/settings.json")
    p_set.add_argument("--model")
    p_show = ps.add_parser("show", help="inspect configured project egress policies")
    p_show.add_argument("--project")

    vs = sub.add_parser("vault-sync", help="synchronize isolated Markdown mirror under <home>/vault/")
    vs.add_argument("--no-import-private", action="store_true")

    rdel = sub.add_parser("repo-delegate", help="hard-isolated repo analysis and frozen write execution")
    rds = rdel.add_subparsers(dest="repo_delegation_command", required=True)
    r_an = rds.add_parser("analyze", help="run Phase 1 read-only analysis and freeze candidate plans")
    r_an.add_argument("--project", required=True)
    r_an.add_argument("--query", help="optional shared-context search keywords")
    r_q = r_an.add_mutually_exclusive_group(required=True)
    r_q.add_argument("--body-file", type=Path)
    r_q.add_argument("--stdin", action="store_true")
    r_run = rds.add_parser("run", help="execute a frozen repo-write plan once")
    r_run.add_argument("id")
    r_run.add_argument("--approve", required=True, help="64-char approval_sha256")

    tg = sub.add_parser("telegram", help="manage private-chat Telegram pairing")
    tgs = tg.add_subparsers(dest="telegram_command", required=True)
    t_pair = tgs.add_parser("pair-open", help="open a 3-minute one-shot private-chat pairing window")
    t_pair.add_argument("--allow-additional", action="store_true")
    tgs.add_parser("owners", help="list paired Telegram owner user IDs")

    dm = sub.add_parser("daemon", help="run local 127.0.0.1 scoped HTTP/MCP bridge and Telegram poller")
    dms = dm.add_subparsers(dest="daemon_command", required=True)
    d_run = dms.add_parser("run", help="start foreground daemon")
    d_run.add_argument("--port", type=int)

    return p


def read_body(a):
    if a.stdin:
        raw = sys.stdin.buffer.read(16001)
    elif a.body_file is not None:
        with a.body_file.open("rb") as f:
            raw = f.read(16001)
    else:
        return None
    if len(raw) > 16000:
        raise ValueError("note input exceeds 16000 bytes")
    return raw.decode("utf-8-sig")


def dispatch(a, home):
    match a.command:
        case "serve-review":
            from .code_review import build_server
            build_server(home, a.client).run()
            return None
        case "init":
            store.initialize(auth_policy.ensure_outside_repo(home))
            return {"home": str(home)}
        case "add":
            return {"id": store.add_private(home, a.project, a.title, read_body(a), a.source)}
        case "edit":
            return {"id": store.update_private(home, a.id, title=a.title,
                                               body=read_body(a), source=a.source),
                    "status": "private_updated"}
        case "list":
            return store.list_notes(home, "shared" if a.shared else "private", a.project)
        case "show":
            return store.get_note(home, "shared" if a.shared else "private", a.id)
        case "publish":
            if not a.confirm:
                return {"status": "preview", "note": store.preview_publish(home, a.id, source_alias=a.source_alias)}
            return {"id": a.id, "status": store.publish(home, a.id, source_alias=a.source_alias)}
        case "revoke" | "delete-private":
            store.delete_note(home, "shared" if a.command == "revoke" else "private", a.id)
            return {"id": a.id, "status": "removed"}
        case "inbox":
            return store.proposals(home)
        case "accept" | "reject":
            store.review(home, a.id, a.command == "accept")
            return {"id": a.id, "status": "private" if a.command == "accept" else "rejected"}
        case "export":
            data = {"format": 1, "shared": store.list_notes(home, "shared")}
            if a.include_private:
                data["private"] = store.list_notes(home, "private")
                data["inbox"] = store.proposals(home)
            fd = os.open(a.file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            return {"status": "exported"}
        case "serve":
            from .server import run
            run(home, a.project, a.client, proposals_enabled=a.allow_proposals)
            return None
        case "delegate":
            if not (home / "dispatch.sqlite3").is_file():
                raise ValueError("run init with this data directory before delegating")
            match a.delegation_command:
                case "plan":
                    return delegation.prepare(home, a.agent, a.project, read_body(a), query=a.query,
                                              binary=a.binary, profile=a.codex_home,
                                              endpoint=a.claude_endpoint, model=a.model)
                case "show":
                    return delegation.inspect(home, a.id)
                case "run":
                    return delegation.approve_and_run(home, a.id, a.approve)
                case "cancel":
                    return delegation.cancel(home, a.id)
        case "search":
            proj = "all" if a.all else a.project
            return briefing.search_owner(home, a.query, project=proj, include_private=a.private, limit=a.limit)
        case "brief":
            return briefing.build_session_brief(
                home, a.project, focus_query=a.query, for_web=False, include_owner_inbox_titles=True
            )
        case "config":
            match a.config_command:
                case "show":
                    cfg = auth_policy.load_runtime_config(home)
                    dumped = cfg.model_dump(mode="json")
                    dumped["telegram"]["bot_token"] = "***" if cfg.telegram.bot_token else ""
                    dumped["router"]["api_key"] = "***" if cfg.router.api_key else ""
                    dumped["providers"]["deepseek_api_key"] = "***" if cfg.providers.deepseek_api_key else ""
                    dumped["providers"]["openai_api_key"] = "***" if cfg.providers.openai_api_key else ""
                    return dumped
                case "allow-origin":
                    return auth_policy.allow_extension_origin(home, a.origin)
                case "log-dir":
                    return auth_policy.configure_log_dir(home, a.directory)
                case "telegram":
                    en = True if a.enable else (False if a.disable else None)
                    return auth_policy.configure_telegram_settings(
                        home, enabled=en, bot_token=a.bot_token, proxy_url=a.proxy
                    )
                case "router":
                    en = True if a.enable else (False if a.disable else None)
                    sp = True if a.strict_privacy else (False if a.no_strict_privacy else None)
                    sa = None if a.sensitive_agents is None else [x.strip() for x in a.sensitive_agents.split(",") if x.strip()]
                    return auth_policy.configure_router_settings(
                        home,
                        enabled=en,
                        provider=a.provider,
                        model=a.model,
                        base_url=a.base_url,
                        api_key=a.api_key,
                        fallback_agent=a.fallback,
                        strict_privacy=sp,
                        sensitive_allowed_agents=sa,
                    )
                case "provider":
                    fcc = True if a.follow_cc_switch else (False if a.no_follow_cc_switch else None)
                    return auth_policy.configure_provider_settings(
                        home,
                        deepseek_api_key=a.deepseek_key,
                        deepseek_model=a.deepseek_model,
                        deepseek_base_url=a.deepseek_url,
                        openai_api_key=a.openai_key,
                        openai_model=a.openai_model,
                        openai_base_url=a.openai_url,
                        claude_binary=a.claude_binary,
                        antigravity_binary=a.agy_binary,
                        antigravity_model=a.agy_model,
                        codex_binary=a.codex_binary,
                        codex_model=a.codex_model,
                        follow_cc_switch=fcc,
                    )
                case "add-obsidian":
                    res = auth_policy.add_obsidian_dir(home, a.directory)
                    res["sync"] = obsidian_index.sync_obsidian_index(home, res["obsidian_dirs"])
                    return res
                case "add-project":
                    return auth_policy.register_project_source(home, a.project, a.path, note=a.note)
                case "memory":
                    en = True if a.enable else (False if a.disable else None)
                    return auth_policy.configure_memory_settings(
                        home,
                        enabled=en,
                        summarizer=a.summarizer,
                        output_dir=a.output_dir,
                        add_exclude_dir=a.exclude_dir,
                        idle_minutes=a.idle_minutes,
                        poll_interval_sec=a.poll_interval,
                    )
        case "memory":
            match a.memory_command:
                case "history" | "undo":
                    from . import revisions
                    if a.memory_command == "history":
                        return revisions.history(home, a.item)
                    return revisions.undo(home, a.item, a.expected_version)
                case "quarantine":
                    from . import lifecycle
                    return lifecycle.manage(home, a.operation, a.marker, confirm=a.confirm)
                case "sync":
                    return episodes.sync_episodes(home, force=a.force, confirmed_missing=a.confirm_missing)
                case "recent":
                    return {
                        **episodes.ensure_index(home),
                        "sessions": episodes.get_recent_sessions(
                            home, source=a.source, limit=a.limit, auto_sync=False
                        )
                    }
                case "status":
                    stats = episodes.get_episode_stats(home)
                    pending = memory_consolidator.list_pending_inferences(home)
                    topics = memory_consolidator.list_topics(home)
                    core = memory_consolidator.read_core_memory(home)
                    return {
                        **stats, **episodes.index_status(home),
                        "pending_inferences": len(pending),
                        "tracked_topics": len(topics),
                        "user_md_chars": len(core["user"]),
                        "situational_facts_count": core["facts_count"],
                        "output_dir": core["output_dir"],
                    }
                case "search":
                    return episodes.search_page(
                        home, a.query, source=a.source, limit=a.limit, fresh=a.fresh, cursor=a.cursor,
                        project=a.project, sources=a.sources, since=a.since, until=a.until,
                        role=a.role, exclude_session_id=a.exclude_session_id, group_by=a.group_by, sort=a.sort,
                    )
                case "recall":
                    return memory_consolidator.recall_for_turn(home, a.query, project=a.project)
                case "topics":
                    return memory_consolidator.list_topics(home)
                case "consolidate":
                    episodes.sync_episodes(home)
                    return memory_consolidator.consolidate_pending(
                        home,
                        limit=a.limit,
                        include_active=a.include_active,
                        sleep_sec=a.sleep,
                    )
                case "pending":
                    return memory_consolidator.list_pending_inferences(home)
                case "approve":
                    if not a.all and not a.id:
                        raise ValueError("provide an inference ID or pass --all")
                    return memory_consolidator.review_inference(
                        home, a.id or "", approve=True, approve_all=a.all
                    )
                case "reject":
                    return memory_consolidator.review_inference(home, a.id, approve=False)
        case "serve-assistant":
            from .server import run_assistant
            run_assistant(home)
            return None
        case "logs":
            return query_logger.tail_query_logs(home, limit=a.tail)
        case "ask":
            q_text = read_body(a) if a.stdin else " ".join(a.question).strip()
            if not q_text:
                raise ValueError("provide a question or pass --stdin")
            return router.ask(home, q_text, project=a.project, dry_run=a.dry_run)
        case "handoff":
            from .handoff import prepare_handoff
            return prepare_handoff(home, a.project, session_id=a.session_id, query=a.query,
                                   exclude_session_id=a.exclude_session_id, since=a.since, until=a.until,
                                   max_tokens=a.max_tokens)
        case "connection":
            if a.operation == "issue":
                return auth_policy.issue_connection(home, a.label, a.project, a.grant, a.ttl_days, a.vault)
            return auth_policy.manage_connection(home, a.operation, getattr(a, "id", None), getattr(a, "keep", ()))
        case "token":
            match a.token_command:
                case "issue":
                    projs = [p.strip() for p in a.projects.split(",") if p.strip()]
                    return auth_policy.issue_client_token(
                        home, a.client, projs, allow_proposals=a.allow_proposals
                    )
                case "list":
                    return auth_policy.list_client_tokens(home)
                case "revoke":
                    return auth_policy.revoke_client_token(home, a.id)
        case "policy":
            match a.policy_command:
                case "set":
                    return auth_policy.set_project_policy(
                        home, a.project, scope=a.scope, repo_path=a.repo, agent=a.agent,
                        binary=a.binary, endpoint=a.endpoint, model=a.model,
                        from_cc_switch=a.from_cc_switch,
                    )
                case "show":
                    if a.project:
                        return auth_policy.get_project_policy(home, a.project)
                    return auth_policy.list_project_policies(home)
        case "vault-sync":
            return vault_sync.sync_vault(home, import_private_edits=not a.no_import_private)
        case "repo-delegate":
            match a.repo_delegation_command:
                case "analyze":
                    return repo_delegation.analyze_readonly(home, a.project, read_body(a), query=a.query)
                case "run":
                    return repo_delegation.approve_and_run_repo_plan(home, a.id, a.approve)
        case "telegram":
            match a.telegram_command:
                case "pair-open":
                    return auth_policy.open_telegram_pair_window(home, allow_additional=a.allow_additional)
                case "owners":
                    return {"owners": auth_policy.get_telegram_owners(home)}
        case "remind":
            match a.remind_command:
                case "check":
                    return reminders.check_and_notify(
                        home,
                        lead_days=a.days,
                        dry_run=a.dry_run,
                        include_sent=a.include_sent,
                    )
                case "reset":
                    return {"cleared": reminders.reset_sent(home)}
        case "check-restore":
            from .lifecycle import check_restore
            return check_restore(home, a.candidate)
        case "doctor":
            from .executors import doctor
            return doctor(home, probe=a.probe)
        case "task":
            match a.task_command:
                case "cancel":
                    return tasks.cancel(home, a.task_id)
                case "retry":
                    return tasks.retry(home, a.task_id)
                case "show":
                    return tasks.get_task(home, a.task_id)
                case "list":
                    return {"tasks": tasks.list_tasks(home, limit=a.limit)}
        case "daemon":
            from .daemon import run_daemon
            run_daemon(home, port=a.port)
            return None
    raise AssertionError("unhandled command")


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        if a.command == "browser-demo":
            from . import browser_demo
            if a.browser_command == "serve":
                browser_demo.serve()
                return 0
            return browser_demo.launch(a.tunnel_client, a.tunnel_id)
        result = dispatch(a, a.home.expanduser().resolve())
        if result is not None:
            # Own the encoding for PowerShell redirection and subprocess clients.
            sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except (ValueError, PermissionError, OSError, sqlite3.Error, RuntimeError) as e:
        print(f"personal-ai-hub: {e}", file=sys.stderr)
        return 1
    return 0
