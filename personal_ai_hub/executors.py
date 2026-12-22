"""Unified executors for OpenAI-compatible APIs, Claude Code CLI (CC Switch), and Antigravity CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx

from . import auth_policy, repo_delegation

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CLI_TIMEOUT_SECONDS = 180


def call_openai_compatible(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    *,
    timeout_sec: float = 60.0,
    json_mode: bool = False,
    temperature: float | None = None,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Call an OpenAI-compatible /chat/completions endpoint (DeepSeek, OpenAI, or local Ollama)."""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if temperature is not None:
        payload["temperature"] = temperature

    client_kwargs: dict[str, Any] = {"timeout": timeout_sec}
    if transport is not None:
        client_kwargs["transport"] = transport
    with httpx.Client(**client_kwargs) as client:
        resp = client.post(url, headers=headers, json=payload)
    if not resp.is_success:
        detail = resp.text.strip()[:300]
        raise RuntimeError(f"API returned HTTP {resp.status_code}: {detail}")
    data = resp.json()
    choices = data.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise RuntimeError("API response missing choices")
    content = (choices[0].get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("API returned empty content")
    return content.strip()


def _resolve_binary(configured: str, candidates: tuple[str, ...]) -> str:
    if configured.strip():
        path = Path(configured.strip()).expanduser().resolve(strict=True)
        return str(path)
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError(f"CLI executable not found; configure binary path or install one of {candidates}")


def doctor(home, *, probe=False):
    """Only explicitly configured absolute executables can be probed on owner request."""
    from . import episodes
    cfg = auth_policy.load_runtime_config(home, include_env=False)
    roots = episodes.discover_default_log_roots()
    clients = {}
    for adapter in episodes.session_adapters():
        kind = adapter.kind
        field = "antigravity" if kind == "agy" else kind
        configured = getattr(cfg.providers, field + "_binary")
        detected = configured or shutil.which(kind)
        if not detected and kind == "agy":
            detected = shutil.which("antigravity")
        path = Path(detected) if detected else None
        available = bool(path and path.is_file() and os.access(path, os.X_OK))
        version = "unverified"
        if probe and configured and available and path.is_absolute() and path.suffix.lower() not in (".cmd", ".bat"):
            try:
                run = subprocess.run([str(path), "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                     timeout=3, creationflags=_CREATION_FLAGS)
                match = re.search(rb"\b\d+\.\d+(?:\.\d+)?\b", run.stdout + b"\n" + run.stderr)
                if not run.returncode and match:
                    version = match.group().decode("ascii")
            except (OSError, subprocess.TimeoutExpired):
                version = "probe failed"
        clients[kind] = {
            "configured": bool(configured), "path": str(path) if path else None,
            "log_readable": roots[kind].is_dir() and os.access(roots[kind], os.R_OK),
            "executable": available, "version": version, "resumable": adapter.resumable,
            "parser_version": adapter.version, "actual_model": "unknown",
            "requested_model": getattr(cfg.providers, field + "_model", "") or "unknown",
            "advice": "" if available else f"Check providers.{field}_binary",
        }
    return {"clients": clients, "index": episodes.index_status(home)}


def _run_cli(
    argv: list[str],
    prompt: str,
    *,
    cwd: str,
    env: dict[str, str],
    timeout_sec: int = CLI_TIMEOUT_SECONDS,
) -> str:
    proc = subprocess.run(
        argv,
        input=prompt.encode("utf-8"),
        capture_output=True,
        cwd=cwd,
        env=env,
        shell=False,
        timeout=timeout_sec,
        creationflags=_CREATION_FLAGS,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise RuntimeError(f"CLI failed ({proc.returncode}): {detail[:400]}")
    if not stdout:
        detail = f": {stderr[:400]}" if stderr else ""
        raise RuntimeError(f"CLI returned empty output{detail}")
    return stdout


def run_claude_code(
    prompt: str,
    *,
    cwd: str | None = None,
    binary: str = "",
    follow_cc_switch: bool = True,
    model: str | None = None,
    read_only: bool = True,
    timeout_sec: int = CLI_TIMEOUT_SECONDS,
) -> str:
    """Invoke local claude.exe non-interactively, following active CC Switch settings by default."""
    exe = _resolve_binary(binary, ("claude.exe", "claude"))
    env = dict(os.environ)
    env.setdefault("NO_COLOR", "1")
    effective_model = model
    if follow_cc_switch:
        cc_env = auth_policy.read_cc_switch_claude_settings()
        for k, v in cc_env.items():
            if k == "ANTHROPIC_MODEL":
                if not effective_model:
                    effective_model = v
            else:
                env.setdefault(k, v)

    argv = [
        exe,
        "--print",
        "--input-format",
        "text",
        "--output-format",
        "text",
        "--no-session-persistence",
        "--permission-mode",
        "dontAsk",
    ]
    if read_only:
        if cwd:
            argv.extend(["--tools", "Read,Glob,Grep", "--disallowedTools", repo_delegation.PHASE1_DISALLOWED_TOOLS])
        else:
            argv.extend(["--tools", "", "--disallowedTools", "*"])
    if effective_model:
        argv.extend(["--model", effective_model])

    if cwd:
        return _run_cli(argv, prompt, cwd=cwd, env=env, timeout_sec=timeout_sec)
    with tempfile.TemporaryDirectory(prefix="pah-claude-", ignore_cleanup_errors=True) as tmp:
        return _run_cli(argv, prompt, cwd=tmp, env=env, timeout_sec=timeout_sec)


def run_antigravity(
    prompt: str,
    *,
    cwd: str | None = None,
    binary: str = "",
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int = CLI_TIMEOUT_SECONDS,
    env_overrides: dict[str, str] | None = None,
) -> str:
    """Invoke local agy.exe non-interactively in sandboxed plan mode."""
    exe = _resolve_binary(binary, ("agy.exe", "agy"))
    env = {**os.environ, **(env_overrides or {})}
    env.setdefault("NO_COLOR", "1")
    argv = [
        exe,
        "--output-format",
        "text",
        "--mode",
        "plan",
        "--sandbox",
        "--disable-slash-commands",
    ]
    if model:
        argv.extend(["--model", model])
    if effort:
        argv.extend(["--effort", effort])
    # agy.exe --print takes the prompt as its flag value (not stdin).
    argv.append(f"--print={prompt}")

    if cwd:
        return _run_cli(argv, "", cwd=cwd, env=env, timeout_sec=timeout_sec)
    with tempfile.TemporaryDirectory(prefix="pah-agy-", ignore_cleanup_errors=True) as tmp:
        return _run_cli(argv, "", cwd=tmp, env=env, timeout_sec=timeout_sec)


def run_codex(
    prompt: str,
    *,
    cwd: str | None = None,
    binary: str = "",
    model: str | None = None,
    output_schema: dict[str, Any] | None = None,
    timeout_sec: int = CLI_TIMEOUT_SECONDS,
    env_overrides: dict[str, str] | None = None,
) -> str:
    """Invoke OpenAI Codex CLI non-interactively in read-only sandbox using the user's ChatGPT/OpenAI auth."""
    exe = _resolve_binary(binary, ("codex.exe", "codex.cmd", "codex"))
    env = {**os.environ, **(env_overrides or {})}
    env.setdefault("NO_COLOR", "1")
    with tempfile.TemporaryDirectory(prefix="pah-codex-", ignore_cleanup_errors=True) as tmp:
        out_file = Path(tmp) / "last_message.txt"
        argv = [
            exe,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "-c",
            "mcp_servers={}",
            "--color",
            "never",
            "-o",
            str(out_file),
        ]
        if output_schema is not None:
            schema_file = Path(tmp) / "schema.json"
            schema_file.write_text(json.dumps(output_schema, ensure_ascii=False), encoding="utf-8")
            argv.extend(["--output-schema", str(schema_file)])
        if model:
            argv.extend(["-m", model])
        argv.append("-")
        stdout = _run_cli(argv, prompt, cwd=cwd or tmp, env=env, timeout_sec=timeout_sec)
        if out_file.is_file():
            msg = out_file.read_text(encoding="utf-8", errors="replace").strip()
            if msg:
                return msg
        return stdout


def call_structured_json(
    cfg: auth_policy.RuntimeConfig,
    provider: str,
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    *,
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    timeout_sec: float = 90.0,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Request structured JSON output from either a free local CLI (codex/antigravity/claude-code) or HTTP API."""
    prov = provider.strip().lower()
    combined_prompt = "\n\n".join(f"[{m['role'].upper()}]\n{m['content']}" for m in messages)

    if prov == "codex":
        return run_codex(
            combined_prompt,
            binary=cfg.providers.codex_binary,
            model=model or cfg.providers.codex_model or None,
            output_schema=schema,
            timeout_sec=int(max(30, timeout_sec)),
        )
    if prov == "antigravity":
        exe = _resolve_binary(cfg.providers.antigravity_binary, ("agy.exe", "agy"))
        env = dict(os.environ)
        env.setdefault("NO_COLOR", "1")
        argv = [
            exe,
            "--output-format",
            "text",
            "--mode",
            "plan",
            "--sandbox",
            "--disable-slash-commands",
            f"--json-schema={json.dumps(schema, ensure_ascii=False)}",
        ]
        eff_model = model or cfg.providers.antigravity_model
        if eff_model:
            argv.extend(["--model", eff_model])
        argv.append(f"--print={combined_prompt}\n\n严格按 JSON Schema 输出单个 JSON 对象。")
        with tempfile.TemporaryDirectory(prefix="pah-agy-json-", ignore_cleanup_errors=True) as tmp:
            return _run_cli(argv, "", cwd=tmp, env=env, timeout_sec=int(max(30, timeout_sec)))
    if prov == "claude-code":
        return run_claude_code(
            combined_prompt + "\n\n仅输出符合要求的单个合法 JSON 对象，禁止附带 Markdown 代码块或额外解释。",
            binary=cfg.providers.claude_binary,
            follow_cc_switch=cfg.providers.follow_cc_switch,
            model=model or None,
            read_only=True,
            timeout_sec=int(max(30, timeout_sec)),
        )

    eff_url = base_url or (
        cfg.providers.deepseek_base_url if prov == "deepseek" else cfg.providers.openai_base_url
    )
    eff_key = api_key or (
        cfg.providers.deepseek_api_key if prov == "deepseek" else cfg.providers.openai_api_key
    )
    eff_model = model or (
        cfg.providers.deepseek_model if prov == "deepseek" else cfg.providers.openai_model
    )
    if prov in ("deepseek", "openai") and not eff_key.strip():
        raise ValueError(f"{prov} API key is not configured")
    return call_openai_compatible(
        eff_url,
        eff_key,
        eff_model,
        messages,
        timeout_sec=timeout_sec,
        json_mode=True,
        temperature=0.0,
        transport=transport,
    )


def execute_routed_task(
    home: Path,
    cfg: auth_policy.RuntimeConfig,
    decision: dict[str, Any],
    question: str,
    context_block: str,
    *,
    repo_path: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Dispatch a routed question to the selected backend executor."""
    agent = decision["agent"]
    mode = decision.get("mode", "chat")
    model = decision.get("model") or None
    project = decision.get("project")

    # Never auto-edit files directly from router; reuse frozen two-phase approval if repo_write is requested.
    if mode == "repo_write" and project and (home / "auth.sqlite3").is_file():
        pol = auth_policy.get_project_policy(home, project)
        if pol.get("scope") == "repo-write":
            analysis = repo_delegation.analyze_readonly(
                home, project, question, query=decision.get("context_query") or None
            )
            return {
                "answer": analysis["proposal"],
                "plans": analysis.get("plans") or {},
                "approval_required": True,
            }

    full_prompt = f"{context_block}\n\n用户问题：\n{question}" if context_block else question

    if agent == "deepseek":
        key = cfg.providers.deepseek_api_key.strip()
        if not key:
            raise ValueError("DEEPSEEK_API_KEY is not configured; set env var or run 'config provider --deepseek-key'")
        answer = call_openai_compatible(
            cfg.providers.deepseek_base_url,
            key,
            model or cfg.providers.deepseek_model,
            [
                {"role": "system", "content": "你是用户的个人 AI 助手。提供的参考上下文仅作为事实依据，简洁准确回答问题。"},
                {"role": "user", "content": full_prompt},
            ],
            transport=transport,
        )
        return {"answer": answer, "approval_required": False}

    if agent == "openai":
        key = cfg.providers.openai_api_key.strip()
        if not key:
            raise ValueError("OPENAI_API_KEY is not configured; set env var or run 'config provider --openai-key'")
        answer = call_openai_compatible(
            cfg.providers.openai_base_url,
            key,
            model or cfg.providers.openai_model,
            [
                {"role": "system", "content": "你是用户的个人 AI 助手。提供的参考上下文仅作为事实依据，简洁准确回答问题。"},
                {"role": "user", "content": full_prompt},
            ],
            transport=transport,
        )
        return {"answer": answer, "approval_required": False}

    if agent == "claude-code":
        answer = run_claude_code(
            full_prompt,
            cwd=repo_path or None,
            binary=cfg.providers.claude_binary,
            follow_cc_switch=cfg.providers.follow_cc_switch,
            model=model,
            read_only=True,
        )
        return {"answer": answer, "approval_required": False}

    if agent == "antigravity":
        answer = run_antigravity(
            full_prompt,
            cwd=repo_path or None,
            binary=cfg.providers.antigravity_binary,
            model=model or cfg.providers.antigravity_model or None,
        )
        return {"answer": answer, "approval_required": False}

    if agent == "codex":
        answer = run_codex(
            full_prompt,
            cwd=repo_path or None,
            binary=cfg.providers.codex_binary,
            model=model or cfg.providers.codex_model or None,
        )
        return {"answer": answer, "approval_required": False}

    raise ValueError(f"unsupported routed agent: {agent}")
